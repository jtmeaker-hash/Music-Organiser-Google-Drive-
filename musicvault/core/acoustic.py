"""
First-party local acoustic BPM and Camelot musical key analyzer (`v2.0.6.4`).

Features:
- Zero third-party API calls and zero `TERMS_HOLD` restrictions (`source_family = "local_acoustic"`).
- Pure Python stdlib DSP engine (with optional `ffmpeg` pipe decoding for FLAC/MP3/M4A/AIFF/Ogg and
  native bounded HTTP Range RIFF/WAVE PCM seeking and RFC 9639 mid-file FLAC seeking).
- Three-window sampling (around 20%, 50%, and 75% of track duration) with 2-of-3 consensus agreement,
  breakdown tolerance, and 4:3 triplet-subdivision screening (`0.75x` / `1.333x` hypotheses).
- Multi-band onset-flux autocorrelation + harmonic comb tempogram (`60..215 BPM`) treating alternate
  tempos (`0.5x`, `2.0x`, `0.75x`, `1.333x`) as explicit hypotheses rather than automatic genre-based
  corrections, preserving legitimate high-tempo tracks and holding ambiguous results for review.
- Harmonic-percussive-filtered 12-bin pitch-class chroma (`2.69 Hz` bin resolution, `C2..B6`) scored
  against Krumhansl-Kessler and EDM/Sha'ath tonal profiles (`1A..12B` Camelot) with calibrated standalone
  certainty tiers, so an independently reliable key can be promoted without catalogue corroboration while
  weak, contradictory or genuinely ambiguous estimates remain `LOW` internal hints.
- Genre-aware tempo fold correction for the hardstyle family (>=150 BPM unless genuine `Slowtempo`),
  with the 140-149 BPM overlap held for review unless independent tempo evidence supports doubling.
"""
from __future__ import annotations

import array
import io
import math
import os
import shutil
import struct
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Dict, List, Optional, Sequence, Set, Tuple

from ..models import Candidate, Track
from .matcher import format_display_bpm, is_valid_bpm, is_valid_camelot, normalize_key_to_camelot

TARGET_SR = 11025
WINDOW_SECONDS = 12.0
MIN_VALID_SECONDS = 10.0

# ffmpeg is optional and may be installed anywhere (Termux, Homebrew, a user venv wheel or a CI
# image). Resolve it by capability, never by assuming a distribution-specific absolute path.
_FFMPEG_RESOLVED: Optional[str] = None
_FFMPEG_PROBED = False


def _ffmpeg_capable(path: str) -> bool:
    """True only for an executable that actually runs and identifies itself as ffmpeg."""
    if not path or not os.path.isfile(path) or not os.access(path, os.X_OK):
        return False
    try:
        proc = subprocess.run(
            [path, "-version"], capture_output=True, text=True, timeout=20
        )
    except (OSError, subprocess.SubprocessError):
        return False
    output = ((proc.stdout or "") + (proc.stderr or "")).lower()
    return proc.returncode == 0 and "ffmpeg version" in output


def resolve_ffmpeg_binary(explicit: Optional[str] = None) -> str:
    """Return a capability-validated ffmpeg path, or ``""`` when none is available.

    Candidates are checked in order: the explicit path, ``FFMPEG_BINARY``, ``PATH``, the
    ``imageio-ffmpeg`` wheel binary, then conventional install locations. Every candidate must pass
    a real ``-version`` probe, so a broken or non-executable shim is skipped instead of failing later
    with an opaque decode error.
    """
    global _FFMPEG_RESOLVED, _FFMPEG_PROBED
    if explicit:
        return explicit if _ffmpeg_capable(explicit) else ""
    if _FFMPEG_PROBED:
        return _FFMPEG_RESOLVED or ""
    candidates: List[str] = []
    env_bin = os.environ.get("FFMPEG_BINARY", "").strip()
    if env_bin:
        candidates.append(env_bin)
    which = shutil.which("ffmpeg")
    if which:
        candidates.append(which)
    try:
        import imageio_ffmpeg

        candidates.append(str(imageio_ffmpeg.get_ffmpeg_exe()))
    except Exception:
        pass
    candidates.extend(
        ["/usr/local/bin/ffmpeg", "/usr/bin/ffmpeg", "/opt/homebrew/bin/ffmpeg"]
    )
    for candidate in candidates:
        if _ffmpeg_capable(candidate):
            _FFMPEG_RESOLVED = candidate
            _FFMPEG_PROBED = True
            return candidate
    _FFMPEG_RESOLVED = None
    _FFMPEG_PROBED = True
    return ""

# Pitch class index 0=C, 1=C#, 2=D, 3=D#, 4=E, 5=F, 6=F#, 7=G, 8=G#, 9=A, 10=A#, 11=B -> Camelot
_CAMELOT_MAJOR = ("8B", "3B", "10B", "5B", "12B", "7B", "2B", "9B", "4B", "11B", "6B", "1B")
_CAMELOT_MINOR = ("5A", "12A", "7A", "2A", "9A", "4A", "11A", "6A", "1A", "8A", "3A", "10A")
_NOTE_NAMES = ("C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B")

# Krumhansl-Kessler & Sha'ath/EDM blended tonal profiles (zero-mean unit-norm computed at import)
_RAW_PROFILES: List[Tuple[str, str, Tuple[float, ...]]] = [
    ("edm_major", "major", (6.6, 2.0, 3.5, 2.2, 4.6, 4.0, 2.5, 5.2, 2.4, 3.7, 2.3, 3.4)),
    ("edm_minor", "minor", (6.5, 2.6, 3.5, 5.4, 2.6, 3.5, 2.5, 5.2, 4.0, 2.7, 4.3, 3.2)),
    ("kk_major", "major", (6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88)),
    ("kk_minor", "minor", (6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17)),
]


def _normalize_vec12(vals: Sequence[float]) -> Tuple[float, ...]:
    mean = sum(vals) / 12.0
    centered = [v - mean for v in vals]
    norm_val = math.sqrt(sum(x * x for x in centered)) or 1.0
    return tuple(x / norm_val for x in centered)


_ROTATED_KEY_TEMPLATES: List[Tuple[str, str, str, Tuple[float, ...]]] = []
for _pname, _mode, _prof in _RAW_PROFILES:
    _norm_p = _normalize_vec12(_prof)
    for _root in range(12):
        # Rotate template so index `pc` aligns with pitch class `(pc - root) % 12`
        _rot = tuple(_norm_p[(pc - _root) % 12] for pc in range(12))
        _cam = _CAMELOT_MAJOR[_root] if _mode == "major" else _CAMELOT_MINOR[_root]
        _musical = f"{_NOTE_NAMES[_root]} {'major' if _mode == 'major' else 'minor'}"
        _ROTATED_KEY_TEMPLATES.append((_cam, _musical, _pname, _rot))

# Genre tempo priors: (preferred_min_bpm, preferred_max_bpm) for octave disambiguation
_GENRE_TEMPO_BANDS: Dict[str, Tuple[float, float]] = {
    "Hardstyle": (142.0, 166.0),
    "Hardcore": (160.0, 212.0),
    "Happy Hardcore": (158.0, 182.0),
    "Drum & Bass": (166.0, 182.0),
    "Jungle": (160.0, 180.0),
    "Techno": (128.0, 165.0),
    "House": (118.0, 136.0),
    "Trance": (128.0, 146.0),
    "Hard Bounce": (138.0, 162.0),
    "UK Garage": (126.0, 140.0),
    "Bassline": (130.0, 144.0),
    "Dubstep": (136.0, 152.0),
}

_SUBGENRE_TEMPO_BANDS: Dict[str, Tuple[float, float]] = {
    "Slowtempo": (75.0, 118.0),
    "Euphoric": (146.0, 156.0),
    "Rawstyle": (150.0, 166.0),
    "Xtra Raw": (154.0, 170.0),
    "Uptempo": (185.0, 215.0),
    "Frenchcore": (185.0, 212.0),
    "UK Hardcore": (165.0, 180.0),
    "Hard Techno": (142.0, 165.0),
    "Hypertechno": (145.0, 168.0),
}


ACOUSTIC_ANALYZER_VERSION = "2.2.0"

# Minimum 2x autocorrelation support required before a hardstyle-family fold correction is applied.
# Measured on synthetic kick patterns at 75-80 BPM: the genuine double-time harmonic peak scores
# 0.44-0.46 of the fundamental, while an unsupported alternate sits far below. The genre tempo band
# additionally constrains the outcome, so this is lower than the 0.45 catalogue-corroboration gate
# but still requires a substantial harmonic peak rather than a blanket multiplication.
_HARDSTYLE_FOLD_MIN_SCORE_RATIO = 0.40

# Above this doubled tempo the fold is applied on autocorrelation + band support alone. Below it
# (140-149 BPM) a genuine 70-74.5 BPM track and a folded hardstyle track are indistinguishable from
# the onset envelope, so independent tempo evidence is additionally required.
_HARDSTYLE_FOLD_AUTOMATIC_MIN_BPM = 150.0

# Whole plausible full-time window for the hardstyle family, wider than any single subgenre band.
_HARDSTYLE_FOLD_PLAUSIBLE_BAND = (140.0, 166.0)

# Hardstyle-family subgenres (parent genre `Hardstyle`) whose tempos are normally >=150 BPM.
# `Slowtempo` is deliberately listed separately because it is the one legitimate slow member.
_HARDSTYLE_FAMILY_SUBGENRES = frozenset(
    {
        "Euphoric",
        "Rawstyle",
        "Rawphoric",
        "Xtra Raw",
        "Reverse Bass",
        "Uptempo",
        "Frenchcore",
        "Hard Techno",
    }
)


def _is_hardstyle_family(parent_genre: str, subgenre: str) -> bool:
    """True when the track belongs to the hardstyle family and is therefore normally >=150 BPM."""
    if (parent_genre or "").strip().casefold() == "hardstyle":
        return True
    return (subgenre or "").strip() in _HARDSTYLE_FAMILY_SUBGENRES


@dataclass
class AcousticAnalysisResult:
    """Complete structured outcome of first-party local acoustic analysis."""
    file_id: str
    content_version: str = ""
    status: str = "completed"  # 'completed', 'insufficient_audio', 'decode_error', 'range_cap_exceeded'
    raw_bpm: Optional[float] = None
    bpm: Optional[int] = None
    bpm_confidence: str = "LOW"
    bpm_reason: str = ""
    octave_corrected: bool = False
    bpm_prominence: float = 0.0
    bpm_window_spread: Optional[float] = None
    raw_key: str = ""
    key: str = ""
    key_confidence: str = "LOW"
    key_reason: str = ""
    key_correlation: float = 0.0
    key_margin: float = 0.0
    seconds_analyzed: float = 0.0
    windows_analyzed: int = 0
    bytes_transferred: int = 0
    analysis_ms: float = 0.0
    decode_method: str = ""
    error_text: str = ""
    analyzer_version: str = ACOUSTIC_ANALYZER_VERSION
    range_requests: int = 0
    hydration_bytes: int = 0
    embedded_bpm_ref: str = ""
    embedded_key_ref: str = ""
    bpm_disagreement: bool = False
    key_disagreement: bool = False
    key_mode_ambiguous: bool = False
    window_peaks: List[float] = field(default_factory=list)
    agreeing_windows: int = 0
    breakdown_windows: int = 0
    alternate_tempos: List[Dict[str, Any]] = field(default_factory=list)
    hydrated_metadata: Optional[Any] = None
    hydrated_recognized: bool = False

    def field_validation(self) -> Dict[str, Dict[str, Any]]:
        """Independent BPM and key acceptance decisions (v2.2.2).

        Tempo and harmony are measured by separate DSP paths and have separate analyzer-version
        minima. A key that fails its certainty or version gate must never make an independently
        validated BPM ineligible (or the reverse). This report is the one place the promotion rule
        is stated; :meth:`to_candidate` consumes it rather than re-deriving a shared verdict.
        """
        # Local import: acoustic_evidence imports this module's analyzer constant.
        from .acoustic_evidence import analyzer_version_supports_field

        promotable = ("HIGH", "MEDIUM")
        out: Dict[str, Dict[str, Any]] = {}
        for field_name, value, confidence, reason in (
            ("bpm", self.bpm, self.bpm_confidence, self.bpm_reason),
            ("key", self.key, self.key_confidence, self.key_reason),
        ):
            present = value is not None and (field_name != "key" or bool(str(value).strip()))
            confidence_ok = str(confidence or "").upper() in promotable
            version_ok = analyzer_version_supports_field(self.analyzer_version, field_name)
            eligible = bool(self.status == "completed" and present and confidence_ok and version_ok)
            if eligible:
                decision_reason = reason or f"{field_name}_validated"
            elif self.status != "completed":
                decision_reason = f"analysis_{self.status or 'incomplete'}"
            elif not present:
                decision_reason = f"{field_name}_not_measured"
            elif not version_ok:
                decision_reason = (
                    f"analyzer_version_stale_for_{field_name}:"
                    f"{self.analyzer_version or 'missing'}"
                )
            else:
                decision_reason = reason or f"{field_name}_below_certainty_gate"
            out[field_name] = {
                "field": field_name,
                "value": value,
                "confidence": str(confidence or ""),
                "promotable_confidence": confidence_ok,
                "present": present,
                "analyzer_version": self.analyzer_version,
                "analyzer_version_supported": version_ok,
                "eligible_for_promotion": eligible,
                "status": "eligible" if eligible else ("held" if present else "unavailable"),
                "provisional": bool(eligible and str(confidence or "").upper() == "MEDIUM"),
                "held": bool(present and not eligible),
                "reason": decision_reason,
            }
        return out

    def to_dict(self) -> Dict[str, Any]:
        return {
            "file_id": self.file_id,
            "content_version": self.content_version,
            "status": self.status,
            "raw_bpm": self.raw_bpm,
            "bpm": self.bpm,
            "bpm_display": format_display_bpm(self.bpm) if self.bpm is not None else "",
            "bpm_confidence": self.bpm_confidence,
            "bpm_reason": self.bpm_reason,
            "octave_corrected": self.octave_corrected,
            "bpm_prominence": round(self.bpm_prominence, 3),
            "bpm_window_spread": round(self.bpm_window_spread, 3) if self.bpm_window_spread is not None else None,
            "raw_key": self.raw_key,
            "key": self.key,
            "key_confidence": self.key_confidence,
            "key_reason": self.key_reason,
            "key_correlation": round(self.key_correlation, 4),
            "key_margin": round(self.key_margin, 4),
            "seconds_analyzed": round(self.seconds_analyzed, 2),
            "windows_analyzed": self.windows_analyzed,
            "bytes_transferred": self.bytes_transferred,
            "analysis_ms": round(self.analysis_ms, 1),
            "decode_method": self.decode_method,
            "error_text": self.error_text,
            "analyzer_version": self.analyzer_version,
            "range_requests": self.range_requests,
            "hydration_bytes": self.hydration_bytes,
            "embedded_bpm_ref": self.embedded_bpm_ref,
            "embedded_key_ref": self.embedded_key_ref,
            "bpm_disagreement": self.bpm_disagreement,
            "key_disagreement": self.key_disagreement,
            "key_mode_ambiguous": self.key_mode_ambiguous,
            "window_peaks": list(self.window_peaks),
            "agreeing_windows": self.agreeing_windows,
            "breakdown_windows": self.breakdown_windows,
            "alternate_tempos": list(self.alternate_tempos),
            "field_validation": self.field_validation(),
        }

    def to_candidate(self, track: Track) -> Optional[Candidate]:
        """
        Convert validated acoustic measurements into a first-party Candidate:
        - BPM: `HIGH` and `MEDIUM` validated results are promoted as integer BPM; `LOW`/conflicting results stay internal.
        - Musical Key: `HIGH` and standalone-`MEDIUM` confidence results are promoted to Candidate/`Tracks`.
          Catalogue corroboration is no longer a precondition for promotion, but standalone promotion requires a
          calibrated certainty gate (multi-window agreement plus correlation/margin), never an embedded tag alone.
        """
        validation = self.field_validation()
        use_bpm = float(int(self.bpm)) if validation["bpm"]["eligible_for_promotion"] else None
        use_key = self.key if validation["key"]["eligible_for_promotion"] else None
        if use_bpm is None and use_key is None:
            return None
        ver = self.content_version or track.metadata.version or track.md5 or track.modified_time or ""
        v_status = "ISRC supported" if (track.metadata.isrc or "").strip() else "Duration supported"
        artists = [track.metadata.artist] if track.metadata.artist else []
        # Local measurements belong to this file content, but their identity labels are only as good
        # as the hydration that produced them. Record which one was used instead of silently
        # stamping a filename-derived title as if it were a hydrated identity (v2.1.3).
        identity_origin = (track.metadata.identity_origin or "").strip()
        identity_trusted = bool(
            (track.metadata.artist or "").strip()
            and (track.metadata.title or "").strip()
            and identity_origin in ("embedded", "sheet_exact_id")
        )
        return Candidate(
            provider="Local Acoustic DSP",
            title=track.metadata.title or track.name,
            artists=artists,
            duration=track.metadata.duration if track.metadata.duration > 0 else None,
            isrc=track.metadata.isrc or None,
            bpm=use_bpm,
            key=use_key,
            genre=[],
            labels=[],
            url="",
            verification=v_status,
            content_version=ver,
            match_confidence="exact",
            source_family="local_acoustic",
            raw_source_genre=[],
            genre_evidence_kind="unknown_provenance",
            source_metadata={
                "evidence_origin": "first_party_local_acoustic_dsp",
                "raw_bpm": self.raw_bpm,
                "octave_corrected": self.octave_corrected,
                "bpm_confidence": self.bpm_confidence,
                "bpm_prominence": round(self.bpm_prominence, 3),
                "bpm_window_spread": self.bpm_window_spread,
                "window_peaks": list(self.window_peaks),
                "agreeing_windows": self.agreeing_windows,
                "breakdown_windows": self.breakdown_windows,
                "alternate_tempos": list(self.alternate_tempos),
                "raw_key": self.raw_key,
                "key_confidence": self.key_confidence,
                "key_reason": self.key_reason,
                "key_mode_ambiguous": self.key_mode_ambiguous,
                "key_correlation": round(self.key_correlation, 4),
                "key_margin": round(self.key_margin, 4),
                "analyzer_version": self.analyzer_version,
                "acoustic_field_validation": validation,
                "bpm_write_eligible": bool(validation["bpm"]["eligible_for_promotion"]),
                "key_write_eligible": bool(validation["key"]["eligible_for_promotion"]),
                "key_dropped_reason": (
                    "" if validation["key"]["eligible_for_promotion"] else validation["key"]["reason"]
                ),
                "decode_method": self.decode_method,
                "content_version": ver,
                "identity_origin": identity_origin,
                "identity_trusted": identity_trusted,
                "identity_source": (
                    "hydrated_metadata" if identity_trusted else "filename_or_partial_identity"
                ),
            },
        )


# ---------------------------------------------------------------------------
# Precomputed Radix-2 FFT (N=2048) for pure-Python Chroma extraction
# ---------------------------------------------------------------------------

_FFT_N = 2048
_FFT_LOG2 = 11
_BITREV_2048 = [int(f"{i:011b}"[::-1], 2) for i in range(_FFT_N)]
_HANN_2048 = [0.5 * (1.0 - math.cos(2.0 * math.pi * i / (_FFT_N - 1))) for i in range(_FFT_N)]
_TWIDDLES_2048: List[Tuple[List[float], List[float]]] = []
for _stage in range(1, _FFT_LOG2 + 1):
    _m = 1 << _stage
    _half = _m >> 1
    _cos_row = [math.cos(-2.0 * math.pi * k / _m) for k in range(_half)]
    _sin_row = [math.sin(-2.0 * math.pi * k / _m) for k in range(_half)]
    _TWIDDLES_2048.append((_cos_row, _sin_row))


def _rfft_mag_2048(frame: Sequence[float]) -> List[float]:
    """Compute magnitude spectrum bins 0..1024 for a 2048-sample real frame."""
    re_buf = [frame[_BITREV_2048[i]] * _HANN_2048[_BITREV_2048[i]] for i in range(_FFT_N)]
    im_buf = [0.0] * _FFT_N
    for s_idx in range(_FFT_LOG2):
        m = 1 << (s_idx + 1)
        half = m >> 1
        cos_r, sin_r = _TWIDDLES_2048[s_idx]
        for base in range(0, _FFT_N, m):
            for k in range(half):
                wr = cos_r[k]
                wi = sin_r[k]
                i1 = base + k
                i2 = i1 + half
                tr = wr * re_buf[i2] - wi * im_buf[i2]
                ti = wr * im_buf[i2] + wi * re_buf[i2]
                u_r = re_buf[i1]
                u_i = im_buf[i1]
                re_buf[i1] = u_r + tr
                im_buf[i1] = u_i + ti
                re_buf[i2] = u_r - tr
                im_buf[i2] = u_i - ti
    half_n = _FFT_N // 2
    return [math.hypot(re_buf[b], im_buf[b]) for b in range(half_n + 1)]


# Map FFT bins (at decimated sr = 5512.5 Hz, bin width = 2.69165 Hz) to pitch classes 0..11
_CHROMA_SR = TARGET_SR / 2.0


def _build_bin_weights(tuning_cents: float = 0.0) -> List[Tuple[int, int, float]]:
    """Map FFT bins to pitch classes with an explicit tuning offset (v2.2.0).

    ``tuning_cents`` corrects a globally detuned track before energy is folded onto a semitone, which
    stops a +20/-20 cent master from splitting one pitch class across two neighbours. The temporal
    median in ``_window_harmonic_chroma`` already removes most kick transients, so the low band is
    not blanket-attenuated: doing that measurably narrowed the margin on real chord progressions.
    """
    weights: List[Tuple[int, int, float]] = []
    for bin_index in range(22, 760):  # ~59 Hz (B1) .. ~2045 Hz (C7)
        freq = bin_index * _CHROMA_SR / _FFT_N
        if freq < 61.7 or freq > 1980.0:
            continue
        midi_f = 69.0 + 12.0 * math.log2(freq / 440.0) - (float(tuning_cents) / 100.0)
        nearest = round(midi_f)
        dev = abs(midi_f - nearest)
        if dev > 0.42:
            continue
        tune_w = math.cos(dev * math.pi / 0.84) ** 2
        reg_w = 1.28 if 62.0 <= freq <= 260.0 else (1.0 if freq <= 880.0 else 0.65)
        weights.append((bin_index, int(nearest) % 12, tune_w * reg_w))
    return weights


_BIN_TO_PC_WEIGHTS = _build_bin_weights(0.0)
_TUNING_WEIGHT_CACHE: Dict[int, List[Tuple[int, int, float]]] = {0: _BIN_TO_PC_WEIGHTS}


def _weights_for_tuning(tuning_cents: float) -> List[Tuple[int, int, float]]:
    """Cache weights per 2-cent bucket so per-window tuning correction stays cheap."""
    bucket = int(round(float(tuning_cents) / 2.0)) * 2
    cached = _TUNING_WEIGHT_CACHE.get(bucket)
    if cached is None:
        cached = _build_bin_weights(float(bucket))
        _TUNING_WEIGHT_CACHE[bucket] = cached
    return cached


def estimate_tuning_cents(spectra: Sequence[Sequence[float]]) -> float:
    """Estimate a global tuning offset in cents from spectral peaks (-50..+50).

    Peaks between 62 Hz and 2 kHz vote on how far they sit from equal temperament. The result is a
    magnitude-weighted circular mean, so one stray partial cannot drag the whole track. Perfectly
    tuned material returns ~0 and the existing behaviour is preserved.
    """
    x_total = 0.0
    y_total = 0.0
    for spectrum in spectra:
        if not spectrum:
            continue
        magnitudes = [spectrum[b] if b < len(spectrum) else 0.0 for b in range(22, 760)]
        positives = sorted(value for value in magnitudes if value > 1e-9)
        if len(positives) < 8:
            continue
        floor = positives[len(positives) // 2]
        threshold = max(floor * 1.5, 1e-6)
        for offset, magnitude in enumerate(magnitudes):
            bin_index = 22 + offset
            if magnitude < threshold:
                continue
            if 0 < offset < len(magnitudes) - 1:
                if magnitude < magnitudes[offset - 1] or magnitude < magnitudes[offset + 1]:
                    continue
            freq = bin_index * _CHROMA_SR / _FFT_N
            midi_f = 69.0 + 12.0 * math.log2(freq / 440.0)
            cents = (midi_f - round(midi_f)) * 100.0
            angle = 2.0 * math.pi * cents / 100.0
            x_total += magnitude * math.cos(angle)
            y_total += magnitude * math.sin(angle)
    if x_total == 0.0 and y_total == 0.0:
        return 0.0
    mean_angle = math.atan2(y_total, x_total)
    cents = max(-50.0, min(50.0, mean_angle * 100.0 / (2.0 * math.pi)))
    # A few cents is estimator noise on noisy material, not a detuned master. Correcting it splits
    # triad energy across neighbouring bins and cost the noise-degraded calibration a tier, so the
    # correction only engages for genuinely offset recordings (>= 5 cents).
    if abs(cents) < 5.0:
        return 0.0
    return cents


# ---------------------------------------------------------------------------
# PCM Decoding: Native RIFF WAVE Range Seeker + FFmpeg Fallback
# ---------------------------------------------------------------------------

def _decode_pcm_bytes_to_mono_11025(
    raw_pcm: bytes,
    src_sr: int,
    channels: int,
    bits_per_sample: int,
    audio_format_code: int,
) -> array.array:
    """Convert interleaved PCM bytes (16/24/32-bit int or 32-bit IEEE float) to mono float32 @ 11025 Hz."""
    out = array.array("f")
    if src_sr <= 0 or channels <= 0 or not raw_pcm:
        return out
    bytes_per_sample = bits_per_sample // 8
    frame_stride = bytes_per_sample * channels
    if frame_stride <= 0:
        return out
    total_frames = len(raw_pcm) // frame_stride
    if total_frames <= 0:
        return out

    step = float(src_sr) / float(TARGET_SR)
    span = max(1, min(8, int(round(step))))
    mv = memoryview(raw_pcm)
    pos_f = 0.0

    # Average across `span` input frames (anti-aliasing lowpass before decimation) and up to 2 channels
    ch_use = min(channels, 2)
    denom = float(ch_use * span)
    scale_16 = 1.0 / 32768.0
    scale_24 = 1.0 / 8388608.0
    scale_32 = 1.0 / 2147483648.0

    while int(pos_f) < total_frames:
        f_start = int(pos_f)
        f_end = min(total_frames, f_start + span)
        n_avg = f_end - f_start
        acc = 0.0
        if audio_format_code == 3 and bits_per_sample == 32:
            for fi in range(f_start, f_end):
                base = fi * frame_stride
                for c in range(ch_use):
                    val = struct.unpack_from("<f", mv, base + c * 4)[0]
                    if math.isfinite(val):
                        acc += max(-1.0, min(1.0, val))
        elif bits_per_sample == 16:
            for fi in range(f_start, f_end):
                base = fi * frame_stride
                for c in range(ch_use):
                    acc += struct.unpack_from("<h", mv, base + c * 2)[0] * scale_16
        elif bits_per_sample == 24:
            for fi in range(f_start, f_end):
                base = fi * frame_stride
                for c in range(ch_use):
                    off = base + c * 3
                    b0, b1, b2 = mv[off], mv[off + 1], mv[off + 2]
                    ival = b0 | (b1 << 8) | (b2 << 16)
                    if ival & 0x800000:
                        ival -= 0x1000000
                    acc += ival * scale_24
        elif bits_per_sample == 32:
            for fi in range(f_start, f_end):
                base = fi * frame_stride
                for c in range(ch_use):
                    acc += struct.unpack_from("<i", mv, base + c * 4)[0] * scale_32
        else:
            break
        out.append(acc / (ch_use * n_avg))
        pos_f += step
    return out


def extract_wav_windows_from_stream(
    stream: BinaryIO,
    window_seconds: float = WINDOW_SECONDS,
    max_pcm_bytes: Optional[int] = None,
) -> Optional[Tuple[List[array.array], str]]:
    """
    Seek directly into RIFF WAVE `fmt ` + `data` chunks and read up to 3 analysis windows
    (20%, 50%, and 75% of track duration) without downloading full uncompressed audio!
    Adapts window length/count automatically for high-bitrate (24-bit 48/96 kHz, 32-bit float) masters
    so ranged reads stay strictly inside `max_pcm_bytes`.
    """
    stream.seek(0, io.SEEK_SET)
    hdr = stream.read(12)
    if len(hdr) < 12 or hdr[:4] not in (b"RIFF", b"RF64") or hdr[8:12] != b"WAVE":
        return None

    offset = 12
    fmt_info: Optional[Tuple[int, int, int, int]] = None
    data_offset: Optional[int] = None
    data_size: Optional[int] = None

    for _ in range(64):
        stream.seek(offset, io.SEEK_SET)
        ch = stream.read(8)
        if len(ch) < 8:
            break
        cid = ch[:4]
        csz = struct.unpack("<I", ch[4:8])[0]
        if cid == b"fmt " and csz >= 16:
            fbytes = stream.read(min(csz, 40))
            audio_fmt, n_ch, sr, _br, _align, bps = struct.unpack("<HHIIHH", fbytes[:16])
            if audio_fmt == 0xFFFE and len(fbytes) >= 40:
                # WAVE_FORMAT_EXTENSIBLE: subformat code is first uint16 of SubFormat GUID at byte 24
                audio_fmt = struct.unpack_from("<H", fbytes, 24)[0]
            fmt_info = (audio_fmt, n_ch, sr, bps)
            if data_offset is not None:
                break
        elif cid == b"data" and csz > 0:
            data_offset = offset + 8
            data_size = csz
            if fmt_info is not None:
                break
        step = 8 + csz + (csz % 2)
        if step <= 0:
            break
        offset += step

    if fmt_info is None or data_offset is None or data_size is None:
        return None
    audio_fmt, n_ch, sr, bps = fmt_info
    if audio_fmt not in (1, 3) or bps not in (16, 24, 32) or n_ch <= 0 or sr <= 0:
        return None

    frame_bytes = n_ch * (bps // 8)
    byte_rate = sr * frame_bytes
    total_sec = data_size / float(byte_rate)
    if total_sec < MIN_VALID_SECONDS:
        return [], "wav_ranged_pcm"

    eff_win_sec = float(window_seconds)
    max_windows = 3
    if max_pcm_bytes is not None and max_pcm_bytes > 0:
        three_win_sec = (max_pcm_bytes / 3.0) / float(byte_rate)
        two_win_sec = (max_pcm_bytes * 0.5) / float(byte_rate)
        if three_win_sec >= 11.5:
            eff_win_sec = min(eff_win_sec, three_win_sec)
            max_windows = 3
        elif two_win_sec >= 11.5:
            eff_win_sec = min(eff_win_sec, two_win_sec)
            max_windows = 2
        else:
            max_windows = 1
            eff_win_sec = min(eff_win_sec, max(MIN_VALID_SECONDS, max_pcm_bytes / float(byte_rate)))

    windows: List[array.array] = []
    if max_windows == 1 or total_sec <= eff_win_sec * 2.2:
        dur_take = min(total_sec, eff_win_sec * (1.0 if max_windows == 1 else 1.6))
        if max_pcm_bytes is not None and max_pcm_bytes > 0:
            dur_take = min(dur_take, max_pcm_bytes / float(byte_rate))
        start_s = max(0.0, (total_sec - dur_take) * 0.5)
        anchors = [(start_s, dur_take)]
    elif max_windows == 2 or total_sec <= eff_win_sec * 3.1:
        anchors = [
            (total_sec * 0.28, eff_win_sec),
            (total_sec * 0.62, eff_win_sec),
        ]
    else:
        anchors = [
            (min(max(0.0, total_sec * 0.20), max(0.0, total_sec - eff_win_sec)), eff_win_sec),
            (min(max(0.0, total_sec * 0.50), max(0.0, total_sec - eff_win_sec)), eff_win_sec),
            (min(max(0.0, total_sec * 0.75), max(0.0, total_sec - eff_win_sec)), eff_win_sec),
        ]

    for start_sec, dur_sec in anchors:
        start_frame = int(start_sec * sr)
        num_frames = int(dur_sec * sr)
        byte_pos = data_offset + start_frame * frame_bytes
        max_avail = max(0, (data_offset + data_size) - byte_pos)
        read_len = min(num_frames * frame_bytes, max_avail)
        read_len -= read_len % frame_bytes
        if read_len <= 0:
            continue
        raw_chunk = _read_stream_window(stream, byte_pos, read_len)
        mono = _decode_pcm_bytes_to_mono_11025(raw_chunk, sr, n_ch, bps, audio_fmt)
        if len(mono) >= int(MIN_VALID_SECONDS * TARGET_SR * 0.5):
            windows.append(mono)
    return windows, "wav_ranged_pcm"


def _read_stream_window(stream: BinaryIO, byte_pos: int, read_len: int) -> bytes:
    """Read `[byte_pos, byte_pos + read_len)` via single contiguous Range request when supported."""
    raw = getattr(stream, "raw", stream)
    if hasattr(raw, "read_contiguous_range"):
        return raw.read_contiguous_range(byte_pos, read_len)
    stream.seek(byte_pos, io.SEEK_SET)
    return stream.read(read_len)


def _stream_range_requests(stream: Any) -> int:
    raw = getattr(stream, "raw", stream)
    return int(getattr(raw, "range_requests", 0) or 0)


# ---------------------------------------------------------------------------
# RFC 9639 FLAC Metadata, Validated SEEKTABLE & CRC-8 Frame-Sync Mid-File Seeker
# ---------------------------------------------------------------------------

_CRC8_FLAC_TABLE: List[int] = []
for _c_init in range(256):
    _crc = _c_init
    for _ in range(8):
        _crc = ((_crc << 1) ^ 0x07) & 0xFF if (_crc & 0x80) else (_crc << 1) & 0xFF
    _CRC8_FLAC_TABLE.append(_crc)

_FLAC_SR_FIXED_MAP: Dict[int, Optional[int]] = {
    0: None,
    1: 88200,
    2: 176400,
    3: 192000,
    4: 8000,
    5: 16000,
    6: 22050,
    7: 24000,
    8: 32000,
    9: 44100,
    10: 48000,
    11: 96000,
}

_FLAC_BPS_FIXED_MAP: Dict[int, Optional[int]] = {
    0: None,
    1: 8,
    2: 12,
    4: 16,
    5: 20,
    6: 24,
    7: 32,
}


def _crc8_flac(buf: bytes | memoryview) -> int:
    crc = 0
    tbl = _CRC8_FLAC_TABLE
    for b in buf:
        crc = tbl[crc ^ b]
    return crc


def _parse_flac_utf8_uint(buf: bytes | memoryview, pos: int) -> Optional[Tuple[int, int]]:
    """Decode RFC 9639 1..7-byte UTF-8 coded frame/sample number, rejecting invalid/overlong sequences."""
    if pos >= len(buf):
        return None
    b0 = buf[pos]
    if b0 < 0x80:
        return b0, pos + 1
    if (b0 & 0xC0) == 0x80 or b0 == 0xFF:
        return None
    if (b0 & 0xE0) == 0xC0:
        total_len, val, min_val = 2, b0 & 0x1F, 0x80
    elif (b0 & 0xF0) == 0xE0:
        total_len, val, min_val = 3, b0 & 0x0F, 0x800
    elif (b0 & 0xF8) == 0xF0:
        total_len, val, min_val = 4, b0 & 0x07, 0x10000
    elif (b0 & 0xFC) == 0xF8:
        total_len, val, min_val = 5, b0 & 0x03, 0x200000
    elif (b0 & 0xFE) == 0xFC:
        total_len, val, min_val = 6, b0 & 0x01, 0x4000000
    else:  # 0xFE (7-byte RFC 9639 36-bit sample index)
        total_len, val, min_val = 7, 0, 0x80000000
    if pos + total_len > len(buf):
        return None
    for i in range(1, total_len):
        bi = buf[pos + i]
        if (bi & 0xC0) != 0x80:
            return None
        val = (val << 6) | (bi & 0x3F)
    if val < min_val:
        return None
    return val, pos + total_len


def validate_flac_frame_header(buf: bytes | memoryview, pos: int, streaminfo: Dict[str, Any]) -> bool:
    """
    Strictly validate an RFC 9639 FLAC audio frame header at `buf[pos:]` against `STREAMINFO`
    (sync + reserved bits + blocksize + sample-rate match + channel match + bit-depth match +
    UTF-8 sample/frame bounds + exact CRC-8). Never trusts a bare 0xFFF8 sync marker!
    """
    mv = memoryview(buf) if not isinstance(buf, memoryview) else buf
    n = len(mv)
    if pos < 0 or pos + 6 > n:
        return False
    b0 = mv[pos]
    b1 = mv[pos + 1]
    if b0 != 0xFF or (b1 & 0xFC) != 0xF8:
        return False
    blocking_strategy = b1 & 0x01
    b2 = mv[pos + 2]
    b3 = mv[pos + 3]
    bs_code = (b2 >> 4) & 0x0F
    sr_code = b2 & 0x0F
    if bs_code == 0 or sr_code == 0x0F:
        return False
    ch_assign = (b3 >> 4) & 0x0F
    bps_code = (b3 >> 1) & 0x07
    if ch_assign > 10 or (b3 & 0x01) != 0 or bps_code not in _FLAC_BPS_FIXED_MAP:
        return False

    frame_ch = (ch_assign + 1) if ch_assign < 8 else 2
    if frame_ch != int(streaminfo["channels"]):
        return False
    exp_bps = _FLAC_BPS_FIXED_MAP[bps_code]
    if exp_bps is not None and exp_bps != int(streaminfo["bits_per_sample"]):
        return False

    utf_res = _parse_flac_utf8_uint(mv, pos + 4)
    if utf_res is None:
        return False
    num_val, cur = utf_res

    tot_samples = int(streaminfo.get("total_samples") or 0)
    min_bs = max(1, int(streaminfo.get("min_blocksize") or 4096))
    max_bs = max(min_bs, int(streaminfo.get("max_blocksize") or 4096))
    if tot_samples > 0:
        if blocking_strategy == 0:
            if num_val * min_bs > tot_samples + max_bs:
                return False
        else:
            if num_val > tot_samples + max_bs:
                return False

    if bs_code == 6:
        cur += 1
    elif bs_code == 7:
        cur += 2
    if cur >= n:
        return False

    si_sr = int(streaminfo["sample_rate"])
    if sr_code in _FLAC_SR_FIXED_MAP:
        fixed_sr = _FLAC_SR_FIXED_MAP[sr_code]
        if fixed_sr is not None and fixed_sr != si_sr:
            return False
    elif sr_code == 12:
        if cur >= n or mv[cur] * 1000 != si_sr:
            return False
        cur += 1
    elif sr_code == 13:
        if cur + 1 >= n or struct.unpack_from(">H", mv, cur)[0] != si_sr:
            return False
        cur += 2
    elif sr_code == 14:
        if cur + 1 >= n or struct.unpack_from(">H", mv, cur)[0] * 10 != si_sr:
            return False
        cur += 2
    else:
        return False

    if cur >= n:
        return False
    return _crc8_flac(mv[pos:cur]) == mv[cur]


def _find_validated_flac_frame_offset(
    buf: bytes | memoryview,
    streaminfo: Dict[str, Any],
    max_scan_bytes: int = 196608,
) -> Optional[int]:
    """Scan `buf` for the first offset passing full RFC 9639 header + STREAMINFO + CRC-8 validation."""
    mv = memoryview(buf) if not isinstance(buf, memoryview) else buf
    limit = min(len(mv) - 6, max(64, int(max_scan_bytes)))
    raw_bytes = bytes(mv[: limit + 6]) if not isinstance(buf, (bytes, bytearray)) else buf
    pos = 0
    while pos <= limit:
        idx = raw_bytes.find(b"\xff", pos, limit + 1)
        if idx < 0:
            break
        if idx + 6 <= len(mv) and (mv[idx + 1] & 0xFC) == 0xF8:
            if validate_flac_frame_header(mv, idx, streaminfo):
                return idx
        pos = idx + 1
    return None


def _parse_vorbis_comment_payload(payload: bytes) -> Dict[str, str]:
    """Parse Vorbis comment key=value UTF-8 strings cleanly in pure stdlib."""
    tags: Dict[str, str] = {}
    if len(payload) < 8:
        return tags
    try:
        vendor_len = struct.unpack_from("<I", payload, 0)[0]
        pos = 4 + vendor_len
        if pos + 4 > len(payload):
            return tags
        count = min(256, struct.unpack_from("<I", payload, pos)[0])
        pos += 4
        for _ in range(count):
            if pos + 4 > len(payload):
                break
            clen = struct.unpack_from("<I", payload, pos)[0]
            pos += 4
            if clen > 65536 or pos + clen > len(payload):
                break
            entry = payload[pos : pos + clen].decode("utf-8", errors="ignore").strip("\x00").strip()
            pos += clen
            if "=" in entry:
                k, v = entry.split("=", 1)
                k_low = k.strip().casefold()
                v_str = v.strip()
                if k_low and v_str and k_low not in tags:
                    tags[k_low] = v_str
    except Exception:
        return tags
    return tags


def inspect_flac_stream_metadata(
    stream: BinaryIO,
    *,
    known_size: int = 0,
    parse_vorbis: bool = True,
) -> Optional[Dict[str, Any]]:
    """
    Parse FLAC `STREAMINFO`, validated `SEEKTABLE`, and `VORBIS_COMMENT` blocks while skipping
    `PICTURE` and `PADDING` blocks via `stream.seek(...)` (downloading ZERO bytes of album art!).
    Uses unbuffered `stream.raw` when available so 4-byte block-header probes never trigger
    64 KiB read-ahead across block boundaries!
    """
    raw_io = getattr(stream, "raw", stream)
    raw_io.seek(0, io.SEEK_SET)
    pre = raw_io.read(10)
    if len(pre) < 4:
        return None
    flac_start = 0
    if pre[:3] == b"ID3" and len(pre) == 10:
        # Synchsafe 28-bit ID3v2 header before fLaC
        s0, s1, s2, s3 = pre[6], pre[7], pre[8], pre[9]
        if max(s0, s1, s2, s3) < 0x80:
            id3_sz = (s0 << 21) | (s1 << 14) | (s2 << 7) | s3
            if 0 <= id3_sz <= 2 * 1024 * 1024:
                flac_start = 10 + id3_sz + (10 if (pre[5] & 0x10) else 0)
                raw_io.seek(flac_start, io.SEEK_SET)
                magic = raw_io.read(4)
                if magic != b"fLaC":
                    return None
            else:
                return None
        else:
            return None
    elif pre[:4] != b"fLaC":
        return None

    offset = flac_start + 4
    streaminfo: Optional[Dict[str, Any]] = None
    seekpoints: List[Tuple[int, int, int]] = []
    seektable_present = False
    seekpoints_rejected = 0
    vorbis_tags: Dict[str, str] = {}
    saw_last = False

    for _ in range(64):
        if known_size > 0 and offset + 4 > known_size:
            return None
        raw_io.seek(offset, io.SEEK_SET)
        bhdr = raw_io.read(4)
        if len(bhdr) < 4:
            return None
        is_last = bool(bhdr[0] & 0x80)
        btype = bhdr[0] & 0x7F
        blen = (bhdr[1] << 16) | (bhdr[2] << 8) | bhdr[3]
        if btype == 127:
            return None  # Invalid per RFC 9639
        body_pos = offset + 4
        next_pos = body_pos + blen
        if known_size > 0 and next_pos > known_size:
            return None

        if btype == 0:
            if blen != 34:
                return None
            raw_si = raw_io.read(34)
            if len(raw_si) != 34:
                return None
            min_bs, max_bs = struct.unpack_from(">HH", raw_si, 0)
            min_fs = (raw_si[4] << 16) | (raw_si[5] << 8) | raw_si[6]
            max_fs = (raw_si[7] << 16) | (raw_si[8] << 8) | raw_si[9]
            packed64 = struct.unpack_from(">Q", raw_si, 10)[0]
            sr = (packed64 >> 44) & 0xFFFFF
            ch = ((packed64 >> 41) & 0x07) + 1
            bps = ((packed64 >> 36) & 0x1F) + 1
            tot_smp = packed64 & 0xFFFFFFFFF
            if not (8000 <= sr <= 192000 and 1 <= ch <= 8 and 8 <= bps <= 32 and min_bs >= 16 and max_bs >= min_bs):
                return None
            streaminfo = {
                "raw_bytes": raw_si,
                "min_blocksize": min_bs,
                "max_blocksize": max_bs,
                "min_framesize": min_fs,
                "max_framesize": max_fs,
                "sample_rate": sr,
                "channels": ch,
                "bits_per_sample": bps,
                "total_samples": tot_smp,
                "duration": round(tot_smp / float(sr), 2) if tot_smp > 0 else 0.0,
            }
        elif btype == 3 and 0 < blen <= 262144 and (blen % 18) == 0 and streaminfo is not None:
            seektable_present = True
            st_bytes = raw_io.read(blen)
            if len(st_bytes) == blen:
                tot_s = int(streaminfo["total_samples"])
                prev_s = -1
                prev_off = -1
                raw_pts: List[Tuple[int, int, int]] = []
                corrupt_table = False
                for p_off in range(0, blen, 18):
                    sp_sample, sp_offset, sp_nsamp = struct.unpack_from(">QQH", st_bytes, p_off)
                    if sp_sample == 0xFFFFFFFFFFFFFFFF:
                        continue  # Placeholder seekpoint
                    if sp_nsamp == 0 or (tot_s > 0 and sp_sample >= tot_s):
                        corrupt_table = True
                        seekpoints_rejected += 1
                        break
                    if sp_sample < prev_s or sp_offset < prev_off:
                        corrupt_table = True
                        seekpoints_rejected += 1
                        break
                    raw_pts.append((sp_sample, sp_offset, sp_nsamp))
                    prev_s = sp_sample
                    prev_off = sp_offset
                if not corrupt_table:
                    seekpoints = raw_pts
        elif btype == 4 and parse_vorbis and 0 < blen <= 131072:
            vc_bytes = raw_io.read(blen)
            if len(vc_bytes) == blen:
                vorbis_tags.update(_parse_vorbis_comment_payload(vc_bytes))

        offset = next_pos
        if is_last:
            saw_last = True
            break

    if streaminfo is None or not saw_last:
        return None
    if known_size > 0:
        if offset >= known_size:
            return None
        audio_bytes = known_size - offset
        valid_pts = [(s, o, n) for (s, o, n) in seekpoints if 0 <= o < audio_bytes]
        if len(valid_pts) != len(seekpoints):
            seekpoints_rejected += len(seekpoints) - len(valid_pts)
            seekpoints = []
    return {
        "streaminfo": streaminfo,
        "audio_data_offset": offset,
        "seektable_present": seektable_present,
        "seekpoints": seekpoints,
        "seekpoints_rejected": seekpoints_rejected,
        "vorbis_tags": vorbis_tags,
    }


def _decode_flac_frame_slice_via_ffmpeg(
    raw_streaminfo_34: bytes,
    frame_slice: bytes,
    window_seconds: float = WINDOW_SECONDS,
    ffmpeg_bin: Optional[str] = None,
) -> Optional[array.array]:
    """
    Synthesize a minimal valid 42-byte `fLaC` + `STREAMINFO` stream around a validated mid-file
    FLAC frame slice and decode `window_seconds` of mono 11025 Hz audio via `ffmpeg -f flac`.
    """
    ff = ffmpeg_bin or resolve_ffmpeg_binary()
    if not Path(ff).is_file() or len(raw_streaminfo_34) != 34 or not frame_slice:
        return None
    synth_stream = b"fLaC\x80\x00\x00\x22" + raw_streaminfo_34 + frame_slice
    cmd = [
        ff,
        "-nostdin",
        "-v",
        "error",
        "-f",
        "flac",
        "-i",
        "pipe:0",
        "-t",
        f"{window_seconds + 0.5:.2f}",
        "-ac",
        "1",
        "-ar",
        str(TARGET_SR),
        "-f",
        "s16le",
        "pipe:1",
    ]
    proc = subprocess.run(cmd, input=synth_stream, capture_output=True, timeout=25, check=False)
    pcm = proc.stdout
    min_pcm_bytes = int(max(MIN_VALID_SECONDS * 0.6, window_seconds * 0.55) * TARGET_SR) * 2
    if not pcm or len(pcm) < min_pcm_bytes:
        return None
    samples = _decode_pcm_bytes_to_mono_11025(pcm, TARGET_SR, 1, 16, 1)
    w_len = int(window_seconds * TARGET_SR)
    return samples[:w_len] if len(samples) > w_len else samples


def extract_flac_windows_from_stream(
    stream: BinaryIO,
    *,
    known_size: int = 0,
    window_seconds: float = WINDOW_SECONDS,
    max_audio_bytes: Optional[int] = None,
    preparsed_meta: Optional[Dict[str, Any]] = None,
    ffmpeg_bin: Optional[str] = None,
) -> Optional[Tuple[List[array.array], str, Dict[str, Any]]]:
    """
    Sample up to three bounded mid-file FLAC windows around 20%, 50%, and 75% of audio duration:
    - Uses validated `SEEKTABLE` offsets where available (`flac_seektable_ranged`), verifying the target
      frame header (`STREAMINFO` match + UTF-8 sample bounds + CRC-8) AND `ffmpeg` frame decoding.
    - Falls back cleanly to byte-proportional seeking + validated RFC 9639 frame-header + CRC-8 scan
      (`flac_framesync_ranged`) when `SEEKTABLE` is absent, sparse, or rejected.
    - Handles short tracks with 1 or 2 bounded windows and falls back safely to bounded prefix decode
      if mid-file frames are malformed — never performing unbounded downloads.
    """
    meta = preparsed_meta if preparsed_meta is not None else inspect_flac_stream_metadata(stream, known_size=known_size)
    if meta is None:
        return None

    si = meta["streaminfo"]
    audio_off = int(meta["audio_data_offset"])
    sr = int(si["sample_rate"])
    tot_samples = int(si["total_samples"])
    dur_s = float(si["duration"])

    file_size = int(known_size or 0)
    if file_size <= 0:
        raw_s = getattr(stream, "raw", stream)
        if getattr(raw_s, "size", None):
            file_size = int(raw_s.size)
        else:
            try:
                cur_p = stream.tell()
                file_size = int(stream.seek(0, io.SEEK_END))
                stream.seek(cur_p, io.SEEK_SET)
            except Exception:
                file_size = 0

    if 0.0 < dur_s < MIN_VALID_SECONDS:
        return [], "flac_short_insufficient", meta

    audio_bytes = max(0, file_size - audio_off) if file_size > audio_off else 0
    budget_cap = int(max_audio_bytes) if (max_audio_bytes and max_audio_bytes > 0) else 6 * 1024 * 1024

    # Short track (<= ~40s) or unknown total size/samples -> single bounded prefix window from audio_off
    if (0.0 < dur_s <= window_seconds * 2.2) or tot_samples <= 0 or audio_bytes < 524288:
        take_len = min(budget_cap, audio_bytes if audio_bytes > 0 else min(budget_cap, 3 * 1024 * 1024))
        if take_len <= 0:
            return [], "flac_empty", meta
        chunk = _read_stream_window(stream, audio_off, take_len)
        sync_idx = _find_validated_flac_frame_offset(chunk, si, max_scan_bytes=min(len(chunk), 65536))
        if sync_idx is None:
            return [], "flac_invalid_frames", meta
        dec = _decode_flac_frame_slice_via_ffmpeg(
            si["raw_bytes"], chunk[sync_idx:], window_seconds=min(dur_s or window_seconds * 1.6, window_seconds * 1.6), ffmpeg_bin=ffmpeg_bin
        )
        if dec is None:
            return [], "flac_decode_failed", meta
        return [dec], "flac_short_single_window", meta

    avg_bps = audio_bytes / max(dur_s, 1.0)
    win_fracs: Tuple[float, ...] = (0.28, 0.62) if dur_s <= window_seconds * 3.1 else (0.20, 0.50, 0.75)
    # Allocate ~(window_seconds + 2.5s) of compressed FLAC bytes + 96 KiB frame-alignment slack per window
    per_win_cap = max(262144, budget_cap // len(win_fracs))
    slice_len = min(per_win_cap, max(393216, int(avg_bps * (window_seconds + 2.5)) + 98304))

    seekpoints: List[Tuple[int, int, int]] = list(meta.get("seekpoints") or [])
    windows: List[array.array] = []
    used_seektable = False
    used_framesync = False

    for frac in win_fracs:
        target_sample = int(tot_samples * frac)
        seek_byte_off: Optional[int] = None
        exact_seekpoint = False

        if seekpoints:
            # Find latest validated seekpoint <= target_sample
            prev_sp: Optional[Tuple[int, int, int]] = None
            next_sp: Optional[Tuple[int, int, int]] = None
            for sp in seekpoints:
                if sp[0] <= target_sample:
                    prev_sp = sp
                elif next_sp is None:
                    next_sp = sp
                    break
            if prev_sp is not None and (target_sample - prev_sp[0]) / float(sr) <= 10.0:
                cand_off = audio_off + int(prev_sp[1])
                if cand_off < file_size:
                    seek_byte_off = cand_off
                    exact_seekpoint = True
            elif prev_sp is not None and next_sp is not None and next_sp[0] > prev_sp[0]:
                # Sparse seektable (>10s gap): interpolate between validated surrounding seekpoints
                alpha_sp = (target_sample - prev_sp[0]) / float(next_sp[0] - prev_sp[0])
                interp_rel = int(prev_sp[1] + alpha_sp * (next_sp[1] - prev_sp[1]))
                seek_byte_off = min(max(audio_off, audio_off + interp_rel), max(audio_off, file_size - slice_len))

        if seek_byte_off is None:
            est_rel = int(audio_bytes * frac)
            seek_byte_off = min(max(audio_off, audio_off + est_rel), max(audio_off, file_size - slice_len))

        avail = max(0, file_size - seek_byte_off)
        read_n = min(slice_len, avail)
        if read_n < 16384:
            continue

        chunk = _read_stream_window(stream, seek_byte_off, read_n)
        if len(chunk) < 64:
            continue

        sync_off: Optional[int] = None
        if exact_seekpoint and validate_flac_frame_header(chunk, 0, si):
            sync_off = 0
        else:
            exact_seekpoint = False
            max_scan = min(len(chunk) - 6, max(131072, int(si.get("max_framesize") or 0) * 2))
            sync_off = _find_validated_flac_frame_offset(chunk, si, max_scan_bytes=max_scan)

        if sync_off is None:
            continue

        win_pcm = _decode_flac_frame_slice_via_ffmpeg(
            si["raw_bytes"], chunk[sync_off:], window_seconds=window_seconds, ffmpeg_bin=ffmpeg_bin
        )
        if win_pcm is not None and len(win_pcm) >= int(MIN_VALID_SECONDS * 0.5 * TARGET_SR):
            windows.append(win_pcm)
            if exact_seekpoint:
                used_seektable = True
            else:
                used_framesync = True

    if windows:
        if used_seektable and not used_framesync:
            method = "flac_seektable_ranged"
        elif used_seektable and used_framesync:
            method = "flac_hybrid_seektable_framesync"
        else:
            method = "flac_framesync_ranged"
        return windows, method, meta

    # Safe bounded prefix fallback if mid-file frames failed validation/decoding
    rem_cap = max(0, min(audio_bytes, budget_cap - len(win_fracs) * slice_len))
    if rem_cap >= 262144:
        p_chunk = _read_stream_window(stream, audio_off, rem_cap)
        p_sync = _find_validated_flac_frame_offset(p_chunk, si, max_scan_bytes=min(len(p_chunk), 65536))
        if p_sync is not None:
            fb_pcm = _decode_flac_frame_slice_via_ffmpeg(
                si["raw_bytes"], p_chunk[p_sync:], window_seconds=window_seconds * 1.5, ffmpeg_bin=ffmpeg_bin
            )
            if fb_pcm is not None:
                return [fb_pcm], "flac_prefix_fallback", meta
    return [], "flac_decode_failed", meta


def decode_compressed_via_ffmpeg(
    audio_bytes_or_path: bytes | Path,
    ffmpeg_bin: Optional[str] = None,
    window_seconds: float = WINDOW_SECONDS,
) -> Tuple[List[array.array], str]:
    """Decode compressed audio (FLAC, MP3, M4A, AIFF, OGG) via ffmpeg into mono 11025 Hz windows."""
    ff = ffmpeg_bin or resolve_ffmpeg_binary()
    if not Path(ff).is_file():
        return [], "ffmpeg_unavailable"

    max_decode_s = int(window_seconds * 3.0)
    cmd = [
        ff,
        "-nostdin",
        "-v",
        "error",
        "-i",
        str(audio_bytes_or_path) if isinstance(audio_bytes_or_path, Path) else "pipe:0",
        "-t",
        str(max_decode_s),
        "-ac",
        "1",
        "-ar",
        str(TARGET_SR),
        "-f",
        "s16le",
        "pipe:1",
    ]
    proc = subprocess.run(
        cmd,
        input=audio_bytes_or_path if isinstance(audio_bytes_or_path, (bytes, bytearray)) else None,
        capture_output=True,
        timeout=30,
        check=False,
    )
    pcm = proc.stdout
    if not pcm or len(pcm) < int(MIN_VALID_SECONDS * TARGET_SR) * 2:
        return [], "ffmpeg_empty_or_error"

    samples = _decode_pcm_bytes_to_mono_11025(pcm, TARGET_SR, 1, 16, 1)
    total_s = len(samples) / float(TARGET_SR)
    if total_s < MIN_VALID_SECONDS:
        return [], "ffmpeg_s16le"

    w_len = int(window_seconds * TARGET_SR)
    if len(samples) >= int(w_len * 3.1):
        s1 = int(len(samples) * 0.20)
        s2 = int(len(samples) * 0.50)
        s3 = min(len(samples) - w_len, int(len(samples) * 0.75))
        return [samples[s1 : s1 + w_len], samples[s2 : s2 + w_len], samples[s3 : s3 + w_len]], "ffmpeg_s16le"
    if len(samples) >= int(w_len * 2.1):
        s1 = int(len(samples) * 0.18)
        s2 = min(len(samples) - w_len, int(len(samples) * 0.55))
        return [samples[s1 : s1 + w_len], samples[s2 : s2 + w_len]], "ffmpeg_s16le"
    return [samples[: min(len(samples), int(w_len * 1.6))]], "ffmpeg_s16le"


# ---------------------------------------------------------------------------
# Tempo (BPM) Estimation + Half-Time / Double-Time Correction
# ---------------------------------------------------------------------------

def _compute_onset_envelope(samples: array.array) -> Tuple[List[float], float]:
    """
    Compute dual-band (low-bass kick <170 Hz + high-frequency transient) onset-strength envelope
    at hop=128 (~86.13 Hz frame rate) with local mean subtraction.
    """
    hop = 128
    env_sr = TARGET_SR / float(hop)
    n_frames = len(samples) // hop
    if n_frames < 64:
        return [], env_sr

    # 1-pole lowpass alpha for ~165 Hz cutoff at 11025 Hz: alpha = 1 - exp(-2*pi*165/11025) ~= 0.0896
    alpha = 0.09
    lp_state = 0.0
    prev_s = 0.0
    prev_bass_log = 0.0
    prev_high_log = 0.0
    raw_flux: List[float] = []

    for f_i in range(n_frames):
        base = f_i * hop
        bass_e = 0.0
        high_e = 0.0
        for j in range(base, base + hop):
            x = samples[j]
            lp_state += alpha * (x - lp_state)
            bass_e += lp_state * lp_state
            dx = x - prev_s
            prev_s = x
            high_e += dx * dx
        b_log = math.log1p(80.0 * (bass_e / hop))
        h_log = math.log1p(120.0 * (high_e / hop))
        if f_i == 0:
            raw_flux.append(0.0)
        else:
            df_b = max(0.0, b_log - prev_bass_log)
            df_h = max(0.0, h_log - prev_high_log)
            raw_flux.append(0.65 * df_b + 0.35 * df_h)
        prev_bass_log = b_log
        prev_high_log = h_log

    # Subtract local moving average (±16 frames ~= ±0.18s) so sustained loudness shifts don't bias ACF
    half_w = 16
    prefix = [0.0] * (n_frames + 1)
    for i, v in enumerate(raw_flux):
        prefix[i + 1] = prefix[i] + v
    cleaned: List[float] = []
    for i, v in enumerate(raw_flux):
        lo = max(0, i - half_w)
        hi = min(n_frames, i + half_w + 1)
        local_mean = (prefix[hi] - prefix[lo]) / float(hi - lo)
        cleaned.append(max(0.0, v - local_mean))

    # Smooth onset spikes with a ~25ms 5-tap Gaussian kernel so fractional-lag BPMs
    # (e.g. 155.0 BPM = 33.34 frames) never lose correlation relative to integer lags!
    smoothed: List[float] = [0.0] * n_frames
    for i in range(n_frames):
        v0 = cleaned[i]
        vm1 = cleaned[i - 1] if i >= 1 else 0.0
        vp1 = cleaned[i + 1] if i + 1 < n_frames else 0.0
        vm2 = cleaned[i - 2] if i >= 2 else 0.0
        vp2 = cleaned[i + 2] if i + 2 < n_frames else 0.0
        smoothed[i] = 0.08 * vm2 + 0.24 * vm1 + 0.36 * v0 + 0.24 * vp1 + 0.08 * vp2
    return smoothed, env_sr


def _harmonic_excluded_prominence(scores: Dict[float, float], target_bpm: float) -> float:
    """
    Compute z-score prominence of `target_bpm` against non-harmonic background lags so a track's
    own 0.5x / 1.5x / 2.0x beat subdivisions do not penalize slow/mid-tempo prominence.
    """
    if not scores:
        return 0.0
    nearest_b = min(scores.keys(), key=lambda b: abs(b - target_bpm))
    bg = [
        sc
        for b, sc in scores.items()
        if min(
            abs(b - nearest_b),
            abs(b - nearest_b * 2.0),
            abs(b - nearest_b * 0.5),
            abs(b - nearest_b * 1.5),
            abs(b - nearest_b * (2.0 / 3.0)),
            abs(b - nearest_b * 0.75),
            abs(b - nearest_b * (4.0 / 3.0)),
        )
        > 3.0
    ]
    if len(bg) < 24:
        bg = list(scores.values())
    mean_bg = sum(bg) / len(bg)
    std_bg = math.sqrt(sum((v - mean_bg) ** 2 for v in bg) / len(bg)) or 1e-6
    return (scores[nearest_b] - mean_bg) / std_bg


def _estimate_window_bpm_scores(env: List[float], env_sr: float) -> Tuple[Dict[float, float], float, float]:
    """
    Evaluate normalized autocorrelation + harmonic pulse comb across 60.0..215.0 BPM (step 0.5 BPM).
    Returns (scores_by_bpm, best_bpm, prominence_zscore).
    """
    n = len(env)
    energy0 = sum(x * x for x in env)
    if n < 120 or energy0 <= 1e-8:
        return {}, 0.0, 0.0

    # Precompute autocorrelation for lags corresponding to 14..230 BPM (supporting 4x bar multiples down to 56 BPM)
    min_lag = max(10, int(env_sr * 60.0 / 230.0))
    max_lag = min(n // 2, int(env_sr * 60.0 / 14.0))
    if max_lag <= min_lag + 4:
        return {}, 0.0, 0.0

    acf: Dict[int, float] = {}
    for lag in range(min_lag, max_lag + 1):
        s = 0.0
        limit = n - lag
        for i in range(limit):
            s += env[i] * env[i + lag]
        # Unbiased overlap normalization
        acf[lag] = s / (energy0 * (limit / float(n)))

    def _interp_acf(lag_f: float) -> float:
        li = int(round(lag_f))
        x = lag_f - li
        vm1 = acf.get(li - 1, acf.get(li, 0.0))
        v0 = acf.get(li, 0.0)
        vp1 = acf.get(li + 1, v0)
        return v0 + 0.5 * x * (vp1 - vm1) + 0.5 * x * x * (vm1 - 2.0 * v0 + vp1)

    scores: Dict[float, float] = {}
    bpm = 60.0
    while bpm <= 215.0:
        lag1 = env_sr * 60.0 / bpm
        # Combine fundamental beat period (1x), 2-beat bar (2x), and 4-beat bar (4x).
        # Penalize false half-time subharmonics (2*T) when the half-lag (T) already carries >=75% of the beat correlation!
        c1 = _interp_acf(lag1)
        c2 = _interp_acf(lag1 * 2.0) if lag1 * 2.0 <= max_lag else c1 * 0.6
        c4 = _interp_acf(lag1 * 4.0) if lag1 * 4.0 <= max_lag else c2 * 0.6
        chalf = _interp_acf(lag1 * 0.5) if lag1 * 0.5 >= min_lag else 0.0
        base_sc = 0.58 * c1 + 0.28 * c2 + 0.14 * c4
        if bpm <= 108.0 and c1 > 0.05 and chalf >= 0.72 * c1:
            # Strong pulse at 2x BPM -> this slow lag is a 2-beat bar multiple, not the fundamental beat
            base_sc *= 0.82
        prior = 1.0 + 0.08 * math.exp(-(((bpm - 142.0) / 46.0) ** 2))
        scores[bpm] = base_sc * prior
        bpm += 0.25

    best_bpm = max(scores, key=scores.__getitem__)
    prominence = _harmonic_excluded_prominence(scores, best_bpm)
    return scores, best_bpm, prominence


def _raw_acf_at_bpm(env: List[float], env_sr: float, bpm: float) -> float:
    """Compute mean-centered unbiased onset-envelope autocorrelation at a single BPM lag."""
    n = len(env)
    if n < 120 or bpm <= 0.0:
        return 0.0
    mean_e = sum(env) / float(n)
    z = [x - mean_e for x in env]
    energy0 = sum(x * x for x in z)
    if energy0 <= 1e-8:
        return 0.0
    lag_f = env_sr * 60.0 / bpm
    lag = int(round(lag_f))
    if lag < 1 or lag >= n // 2:
        return 0.0
    limit = n - lag
    s = sum(z[i] * z[i + lag] for i in range(limit))
    return s / (energy0 * (limit / float(n)))


def _find_consensus_window_group(
    win_peaks: List[float],
    win_proms: List[float],
    win_scores: List[Dict[float, float]],
) -> Tuple[List[int], int, Optional[float]]:
    """
    Identify the largest consensus cluster of active rhythmic windows (prom >= 1.85, peak >= 0.09)
    whose BPM peaks agree within <= 1.5 BPM (or 2x/0.5x octave within <= 1.5 BPM).
    Returns (consensus_indices, breakdown_count, consensus_spread).
    """
    active = [
        i
        for i, (pk, pr, sc) in enumerate(zip(win_peaks, win_proms, win_scores))
        if sc and pr >= 1.85 and max(sc.values()) >= 0.09
    ]
    breakdown_count = len(win_peaks) - len(active)
    if not active:
        return [], breakdown_count, None
    if len(active) == 1:
        return [active[0]], breakdown_count, None

    best_group: List[int] = [active[0]]
    best_spread: Optional[float] = None
    for i in active:
        pi = win_peaks[i]
        group = [i]
        diffs: List[float] = []
        for j in active:
            if j == i:
                continue
            pj = win_peaks[j]
            d = min(abs(pi - pj), abs(pi * 2.0 - pj), abs(pi - pj * 2.0))
            if d <= 1.5:
                group.append(j)
                diffs.append(d)
        if len(group) > len(best_group) or (
            len(group) == len(best_group)
            and diffs
            and (best_spread is None or max(diffs) < best_spread)
        ):
            best_group = sorted(group)
            best_spread = max(diffs) if diffs else 0.0

    if len(best_group) < 2:
        # No 2-window agreement; compute minimum pairwise spread across active windows for diagnostics
        min_pair = min(
            min(
                abs(win_peaks[a] - win_peaks[b]),
                abs(win_peaks[a] * 2.0 - win_peaks[b]),
                abs(win_peaks[a] - win_peaks[b] * 2.0),
            )
            for idx_a, a in enumerate(active)
            for b in active[idx_a + 1 :]
        )
        return active, breakdown_count, round(min_pair, 2)

    return best_group, breakdown_count, round(best_spread if best_spread is not None else 0.0, 2)


def _resolve_tempo_and_octave(
    combined_scores: Dict[float, float],
    win_peaks: List[float],
    win_proms: List[float],
    *,
    parent_genre: str = "",
    subgenre: str = "",
    corroborating_bpms: Optional[Sequence[float]] = None,
    embedded_bpm_hint: Optional[float] = None,
    total_windows: Optional[int] = None,
    agreeing_windows: Optional[int] = None,
    breakdown_windows: int = 0,
    consensus_spread: Optional[float] = None,
    consensus_envs: Optional[List[Tuple[List[float], float]]] = None,
) -> Tuple[Optional[float], Optional[int], bool, str, str, float, Optional[float], bool, List[Dict[str, Any]]]:
    """
    Resolve raw tempo peak, screen alternate tempo hypotheses (0.5x, 2.0x, 0.75x, 1.333x),
    and calibrate confidence using 2-of-3 window consensus and breakdown tolerance.
    Returns (raw_bpm, final_int_bpm, octave_corrected, confidence, reason, prominence,
             window_spread, bpm_disagreement, alternate_tempos).
    """
    if not combined_scores:
        return None, None, False, "LOW", "insufficient rhythmic onset energy", 0.0, None, False, []

    n_win = total_windows if total_windows is not None else len(win_peaks)
    raw_peak = max(combined_scores, key=combined_scores.__getitem__)
    prom = _harmonic_excluded_prominence(combined_scores, raw_peak)

    win_spread: Optional[float] = consensus_spread
    if win_spread is None and len(win_peaks) >= 2:
        p0, p1 = win_peaks[0], win_peaks[1]
        direct_diff = abs(p0 - p1)
        oct_diff = min(abs(p0 * 2.0 - p1), abs(p0 - p1 * 2.0))
        win_spread = min(direct_diff, oct_diff)

    eff_agree = agreeing_windows if agreeing_windows is not None else (
        len(win_peaks) if (win_spread is None or win_spread <= 1.5) else 1
    )

    if n_win >= 2 and eff_agree < 2:
        reason = (
            f"insufficient agreeing rhythmic windows ({eff_agree}/{n_win} active, {breakdown_windows} breakdown)"
            if breakdown_windows > 0
            else f"tempo varies across track sections (spread={win_spread:.1f} BPM)" if win_spread is not None
            else "tempo varies across track sections"
        )
        return (
            round(raw_peak, 2),
            int(round(raw_peak)),
            False,
            "LOW",
            reason,
            prom,
            win_spread,
            False,
            [],
        )

    if prom < 1.85 or max(combined_scores.values()) < 0.09:
        return round(raw_peak, 2), int(round(raw_peak)), False, "LOW", f"weak rhythmic periodicity (z={prom:.2f})", prom, win_spread, False, []

    if win_spread is not None and win_spread > 2.5:
        return (
            round(raw_peak, 2),
            int(round(raw_peak)),
            False,
            "LOW",
            f"tempo varies across track sections (spread={win_spread:.1f} BPM)",
            prom,
            win_spread,
            False,
            [],
        )

    def _score_near(target_b: float) -> Tuple[float, float]:
        best_b = target_b
        best_v = -1e9
        for cand_b, sc in combined_scores.items():
            if abs(cand_b - target_b) <= 1.5 and sc > best_v:
                best_v = sc
                best_b = cand_b
        return best_b, best_v

    chosen_bpm = raw_peak
    octave_corrected = False
    octave_note = ""
    alternate_tempos: List[Dict[str, Any]] = []
    pk_sc = max(combined_scores[raw_peak], 1e-9)

    # Independent tempo references are consulted by the genre-fold guard above and by the octave /
    # conflict logic below, so they are resolved once here.
    valid_refs = [float(r) for r in (corroborating_bpms or []) if is_valid_bpm(r)]

    # Record explicit alternate tempo hypotheses (0.5x, 2.0x, 0.75x, 1.333x) without automatic genre halving
    def _mean_c1(b_val: float) -> float:
        if not consensus_envs:
            return 0.0
        return sum(_raw_acf_at_bpm(e, sr_e, b_val) for e, sr_e in consensus_envs) / float(len(consensus_envs))

    c1_pk = _mean_c1(raw_peak)
    for ratio, kind, min_ratio in (
        (0.5, "half_time", 0.32),
        (2.0, "double_time", 0.32),
    ):
        cand_target = raw_peak * ratio
        if 60.0 <= cand_target <= 215.0:
            alt_b, alt_sc = _score_near(cand_target)
            if alt_sc > 0.0 and (alt_sc / pk_sc) >= min_ratio:
                alternate_tempos.append({
                    "bpm": round(alt_b, 2),
                    "ratio": round(ratio, 3),
                    "score_ratio": round(alt_sc / pk_sc, 3),
                    "kind": kind,
                })
    for ratio, kind, min_c1_ratio in (
        (0.75, "4:3_triplet_subdivision", 0.15),
        (4.0 / 3.0, "3:4_triplet_subdivision", 0.45),
    ):
        cand_target = raw_peak * ratio
        if 60.0 <= cand_target <= 215.0 and c1_pk > 0.05:
            c1_alt = _mean_c1(cand_target)
            c1_ratio = c1_alt / c1_pk
            if c1_ratio >= min_c1_ratio:
                alternate_tempos.append({
                    "bpm": round(cand_target, 2),
                    "ratio": round(ratio, 3),
                    "score_ratio": round(c1_ratio, 3),
                    "kind": kind,
                })

    # 0. Preserve Slowtempo half-time when the 2x harmonic peak (140..215) has a strong 0.5x fundamental
    if subgenre == "Slowtempo" and 140.0 <= chosen_bpm <= 215.0:
        half_b, half_sc = _score_near(chosen_bpm * 0.5)
        if half_sc >= combined_scores[chosen_bpm] * 0.55 and 70.0 <= half_b <= 115.0:
            chosen_bpm = half_b
            octave_corrected = True
            octave_note = "half-time Slowtempo preserved"

    # 0b. Genre-aware fold-down correction (v2.0.6.4): hardstyle-family material is normally >=150 BPM,
    # so a sub-150 reading is usually a half-time fold of the real tempo. Never for genuine Slowtempo.
    # This is a bounded inversion of an observed fold, not a blanket multiplier, and it is split by
    # destination tempo because the documented band (142..166) is wider than the automatic guard:
    #   * 150+ : autocorrelation support inside the genre/subgenre band is sufficient;
    #   * 140-149 : a genuine 70-74.5 BPM track produces the same 2x harmonic peak (measured 0.41-0.45),
    #     so doubling additionally requires INDEPENDENT tempo evidence (corroborating catalogue BPM or
    #     embedded tag). Without it the raw tempo is retained and held for review, never forced.
    pending_low_band_fold: Optional[Tuple[float, float, float]] = None
    if (
        not octave_corrected
        and subgenre != "Slowtempo"
        and chosen_bpm < 150.0
        and _is_hardstyle_family(parent_genre, subgenre)
    ):
        dbl_b, dbl_sc = _score_near(chosen_bpm * 2.0)
        band = _SUBGENRE_TEMPO_BANDS.get(subgenre) or _GENRE_TEMPO_BANDS.get("Hardstyle", (142.0, 166.0))
        fold_ratio = dbl_sc / max(combined_scores[chosen_bpm], 1e-9)
        # Plausibility uses the whole documented hardstyle window (140..166) rather than the
        # subgenre band: a 74 BPM Rawstyle reading is just as ambiguous as a 74 BPM Euphoric one,
        # even though Rawstyle's own band starts at 150.
        plausible = _HARDSTYLE_FOLD_PLAUSIBLE_BAND[0] <= dbl_b <= max(
            _HARDSTYLE_FOLD_PLAUSIBLE_BAND[1], band[1]
        )
        if plausible and is_valid_bpm(dbl_b) and fold_ratio >= _HARDSTYLE_FOLD_MIN_SCORE_RATIO:
            independent_support = any(abs(dbl_b - ref_b) <= 1.5 for ref_b in valid_refs) or (
                embedded_bpm_hint is not None
                and is_valid_bpm(embedded_bpm_hint)
                and abs(dbl_b - float(embedded_bpm_hint)) <= 1.5
            )
            in_supported_band = band[0] <= dbl_b <= band[1]
            if (dbl_b >= _HARDSTYLE_FOLD_AUTOMATIC_MIN_BPM and in_supported_band) or independent_support:
                chosen_bpm = dbl_b
                octave_corrected = True
                octave_note = (
                    f"genre-aware 2x fold correction ({parent_genre or subgenre}: "
                    f"{dbl_b:.1f} BPM, score_ratio={fold_ratio:.2f}"
                    f"{', independent tempo evidence' if independent_support else ''})"
                )
            else:
                pending_low_band_fold = (chosen_bpm, dbl_b, fold_ratio)

    # 1. Check independent reliable catalogue BPMs (`corroborating_bpms`) for octave, exact match, or conflict
    corroborated = False
    ref_octave_compatible = False
    for ref_b in valid_refs:
        if abs(chosen_bpm - ref_b) <= 1.2:
            corroborated = True
            ref_octave_compatible = True
            break
        if subgenre != "Slowtempo" and not octave_corrected and abs(chosen_bpm * 2.0 - ref_b) <= 1.5 and 118.0 <= ref_b <= 215.0:
            dbl_b, dbl_sc = _score_near(chosen_bpm * 2.0)
            if dbl_sc >= combined_scores[chosen_bpm] * 0.45:
                chosen_bpm = dbl_b
                octave_corrected = True
                corroborated = True
                ref_octave_compatible = True
                octave_note = "2x octave-corroborated by independent reference BPM"
                break
        if subgenre != "Slowtempo" and abs(chosen_bpm * 0.5 - ref_b) <= 1.2 and 118.0 <= chosen_bpm <= 215.0:
            ref_octave_compatible = True
            octave_corrected = True
            if not octave_note:
                octave_note = f"2x full-time tempo vs half-time reference ({ref_b:g} BPM)"
            break

    # 2. Acoustic double-time pulse-density check (respecting Slowtempo & slow non-DJ genres;
    # never auto-doubling Pop/Country/Rock/Hip-Hop/R&B/etc. without independent 2x corroboration!)
    _non_doubling_parents = frozenset({
        "Pop", "Country", "Rock", "Hip-Hop", "R&B", "Folk", "Jazz",
        "Classical", "Ambient", "Reggae", "Soul", "Funk",
    })
    if (
        not octave_corrected
        and subgenre != "Slowtempo"
        and parent_genre not in _non_doubling_parents
        and 70.0 <= chosen_bpm <= 96.0
    ):
        dbl_b, dbl_sc = _score_near(chosen_bpm * 2.0)
        if dbl_sc >= combined_scores[chosen_bpm] * 0.80:
            chosen_bpm = dbl_b
            octave_corrected = True
            octave_note = "2x pulse-subdivision prominence"
            for ref_b in valid_refs:
                if abs(chosen_bpm - ref_b) <= 1.2:
                    corroborated = True
                    ref_octave_compatible = True
                    break

    final_int = int(round(chosen_bpm))
    if not is_valid_bpm(final_int):
        return round(raw_peak, 2), None, octave_corrected, "LOW", "out-of-bounds tempo", prom, win_spread, False, alternate_tempos

    # Flag non-octave conflicts against independent catalogue reference BPMs
    if valid_refs and not ref_octave_compatible:
        return (
            round(raw_peak, 2),
            final_int,
            octave_corrected,
            "LOW",
            f"conflicts with independent reference BPM ({valid_refs[0]:g}); flagged for review",
            prom,
            win_spread,
            True,
            alternate_tempos,
        )

    # 3. Evaluate unverified embedded BPM hint (never auto-elevates to HIGH_LOCKED; flags non-octave disagreement!)
    emb_note = ""
    if embedded_bpm_hint is not None and is_valid_bpm(embedded_bpm_hint):
        emb_f = float(embedded_bpm_hint)
        if abs(chosen_bpm - emb_f) <= 1.2:
            emb_note = f"; agrees with embedded BPM tag ({emb_f:g})"
        elif subgenre != "Slowtempo" and abs(chosen_bpm * 0.5 - emb_f) <= 1.2 and 118.0 <= chosen_bpm <= 215.0:
            octave_corrected = True
            if not octave_note:
                octave_note = f"2x full-time tempo vs half-time embedded tag ({emb_f:g} BPM)"
        elif subgenre != "Slowtempo" and not octave_corrected and abs(chosen_bpm * 2.0 - emb_f) <= 1.5 and 118.0 <= emb_f <= 215.0:
            dbl_b, dbl_sc = _score_near(chosen_bpm * 2.0)
            if dbl_sc >= combined_scores[chosen_bpm] * 0.45:
                chosen_bpm = dbl_b
                final_int = int(round(chosen_bpm))
                octave_corrected = True
                octave_note = f"2x octave-aligned with embedded BPM tag ({emb_f:g} BPM)"
            else:
                return (
                    round(raw_peak, 2),
                    final_int,
                    octave_corrected,
                    "LOW",
                    f"disagrees with embedded BPM tag ({emb_f:g} vs acoustic {final_int}); flagged for review",
                    prom,
                    win_spread,
                    True,
                    alternate_tempos,
                )
        else:
            return (
                round(raw_peak, 2),
                final_int,
                octave_corrected,
                "LOW",
                f"disagrees with embedded BPM tag ({emb_f:g} vs acoustic {final_int}); flagged for review",
                prom,
                win_spread,
                True,
                alternate_tempos,
            )

    # 3b. A low-band fold that could not be resolved must not be presented as a confident tempo.
    # Independent evidence for the retained slow reading clears the ambiguity (it is then an ordinary
    # corroborated slow tempo), otherwise the value is kept for audit and held for review.
    if pending_low_band_fold is not None and not octave_corrected:
        low_b = pending_low_band_fold[0]
        slow_supported = any(abs(low_b - ref_b) <= 1.2 for ref_b in valid_refs) or (
            embedded_bpm_hint is not None
            and is_valid_bpm(embedded_bpm_hint)
            and abs(low_b - float(embedded_bpm_hint)) <= 1.2
        )
        if not slow_supported:
            _low_b, dbl_b, fold_ratio = pending_low_band_fold
            return (
                round(raw_peak, 2),
                final_int,
                octave_corrected,
                "LOW",
                f"possible 2x hardstyle fold unresolved ({low_b:.1f} vs {dbl_b:.1f} BPM, "
                f"score_ratio={fold_ratio:.2f}, no independent tempo evidence); retained {final_int} for review",
                prom,
                win_spread,
                False,
                alternate_tempos,
            )

    # 4. Screen 4:3 / 3:4 triplet-subdivision ambiguity unless corroborated at chosen_bpm
    if not corroborated and consensus_envs:
        c1_chosen = _mean_c1(chosen_bpm)
        if c1_chosen > 0.05:
            if chosen_bpm >= 150.0 and chosen_bpm * 0.75 >= 110.0:
                trip_b = chosen_bpm * 0.75
                trip_ratio = _mean_c1(trip_b) / c1_chosen
                if trip_ratio >= 0.15:
                    return (
                        round(raw_peak, 2),
                        final_int,
                        octave_corrected,
                        "LOW",
                        f"ambiguous 4:3 triplet subdivision ({trip_b:.1f} vs {chosen_bpm:.1f} BPM, c1_ratio={trip_ratio:.2f}); held for review",
                        prom,
                        win_spread,
                        False,
                        alternate_tempos,
                    )
            if chosen_bpm <= 160.0 and chosen_bpm * (4.0 / 3.0) <= 215.0:
                trip_b = chosen_bpm * (4.0 / 3.0)
                trip_ratio = _mean_c1(trip_b) / c1_chosen
                if trip_ratio >= 0.45:
                    return (
                        round(raw_peak, 2),
                        final_int,
                        octave_corrected,
                        "LOW",
                        f"ambiguous 3:4 triplet subdivision ({chosen_bpm:.1f} vs {trip_b:.1f} BPM, c1_ratio={trip_ratio:.2f}); held for review",
                        prom,
                        win_spread,
                        False,
                        alternate_tempos,
                    )

    oct_suffix = f" ({octave_note}; raw={raw_peak:.1f})" if octave_corrected else ""
    bd_suffix = f", {breakdown_windows} breakdown tolerated" if breakdown_windows > 0 else ""
    if corroborated and prom >= 2.1:
        return (
            round(raw_peak, 2),
            final_int,
            octave_corrected,
            "HIGH",
            f"local acoustic BPM corroborated by independent metadata (z={prom:.2f}{bd_suffix}){oct_suffix}{emb_note}",
            prom,
            win_spread,
            False,
            alternate_tempos,
        )
    if prom >= 2.05 and max(combined_scores.values()) >= 0.12 and (win_spread is None or win_spread <= 1.5) and (eff_agree >= 2 or n_win == 1):
        return (
            round(raw_peak, 2),
            final_int,
            octave_corrected,
            "MEDIUM",
            f"first-party local acoustic tempo verified across {eff_agree}/{n_win} windows (z={prom:.2f}{bd_suffix}){oct_suffix}{emb_note}",
            prom,
            win_spread,
            False,
            alternate_tempos,
        )
    return (
        round(raw_peak, 2),
        final_int,
        octave_corrected,
        "LOW",
        f"provisional acoustic tempo below standalone certainty threshold (z={prom:.2f}{bd_suffix}){oct_suffix}{emb_note}",
        prom,
        win_spread,
        False,
        alternate_tempos,
    )


# ---------------------------------------------------------------------------
# Musical Key (Camelot 1A..12B) Estimation + Tonal Clarity Validation
# ---------------------------------------------------------------------------

def _window_harmonic_chroma(samples: array.array) -> Optional[List[float]]:
    """
    Decimate 11025 Hz -> 5512.5 Hz with anti-aliasing FIR, extract 2048-point FFT frames every 0.45s,
    suppress broadband percussion transients via 3-frame temporal median harmonic filtering, and
    accumulate pitch-class chroma across tonal frames.
    """
    n_src = len(samples)
    if n_src < TARGET_SR * 6:
        return None

    # 2x anti-aliased decimation (4-tap [0.125, 0.375, 0.375, 0.125])
    dec_len = (n_src - 4) // 2
    dec = [
        0.125 * samples[2 * i]
        + 0.375 * samples[2 * i + 1]
        + 0.375 * samples[2 * i + 2]
        + 0.125 * samples[2 * i + 3]
        for i in range(dec_len)
    ]

    hop = 2480  # ~0.45s at 5512.5 Hz
    spectra: List[List[float]] = []
    for pos in range(0, len(dec) - _FFT_N, hop):
        frame = dec[pos : pos + _FFT_N]
        rms = math.sqrt(sum(x * x for x in frame) / _FFT_N)
        if rms < 1e-4:
            continue
        spectra.append(_rfft_mag_2048(frame))

    if len(spectra) < 5:
        return None

    tuning_cents = estimate_tuning_cents(spectra)
    bin_weights = _weights_for_tuning(tuning_cents)

    chroma_acc = [0.0] * 12
    tonal_frames = 0
    for t_i in range(len(spectra)):
        s_prev = spectra[max(0, t_i - 1)]
        s_cur = spectra[t_i]
        s_next = spectra[min(len(spectra) - 1, t_i + 1)]

        frame_pc = [0.0] * 12
        for b_idx, pc, w in bin_weights:
            # 3-point temporal median suppresses 1-frame percussive kicks/snares!
            a, b, c = s_prev[b_idx], s_cur[b_idx], s_next[b_idx]
            med = a + b + c - min(a, b, c) - max(a, b, c)
            # Log-compressed harmonic magnitude reduces upper-harmonic dominance
            h_mag = math.log1p(12.0 * min(b, med))
            frame_pc[pc] += h_mag * w

        mean_pc = sum(frame_pc) / 12.0
        if mean_pc <= 1e-8:
            continue
        tonality = max(frame_pc) / mean_pc
        if tonality < 1.32:
            # Purely percussive / broadband noise frame -> skip
            continue
        weight = min(2.5, tonality - 1.0)
        for pc in range(12):
            chroma_acc[pc] += (frame_pc[pc] / mean_pc) * weight
        tonal_frames += 1

    if tonal_frames < 3:
        return None
    return chroma_acc


# ---------------------------------------------------------------------------
# Competing harmonic interpretations (v2.0.6.4)
# ---------------------------------------------------------------------------
# A single chord voicing cannot establish a track key. Extended harmony is the dangerous case:
# Cmaj7 (C E G B) literally contains the E-minor triad (E G B), and C6 (C E G A) is an Am7 inversion.
# Template correlation prefers the contained triad because those three pitch classes are the strongest
# observed bins, and the margin test cannot catch it - the runner-up sits further away on the Camelot
# wheel than the contained triad does. The helpers below therefore reason about which triads the
# observed pitch-class set actually contains, instead of which template happens to score best.
_TRIAD_TONE_MIN_RELATIVE = 0.25   # "strong" pitch class: enough energy to be a chord tone
# "Present" means above the track mean. Chroma is mean-centred, so a negative bin is evidence the
# pitch class is *absent*; a noise-degraded minor third can sit only a few percent above the mean
# and is still real (measured +0.4% at noise 0.10), while a power chord's missing third is strongly
# negative (measured -34%). Requiring a larger share of the peak would demote genuinely correct
# noise-degraded keys, which is the regression this threshold exists to avoid.
_TRIAD_COMPLETE_MIN_RELATIVE = 0.0
_TRIAD_CONTEXT_MAX_PCS = 5        # more strong pitch classes than this is a track, not one voicing
_TRIAD_COMPETITOR_MIN_SCORE_RATIO = 0.55  # the rival reading must still explain this share of the best

# Reason marker used by the reports/tests and by `analyze_pcm_windows` to expose mode ambiguity.
_MODE_AMBIGUOUS_MARKER = "relative major/minor mode ambiguous"


def _salient_pitch_classes(norm_c: Sequence[float], min_relative: float = _TRIAD_TONE_MIN_RELATIVE) -> Set[int]:
    peak = max(norm_c) if norm_c else 0.0
    if peak <= 0.0:
        return set()
    if min_relative <= 0.0:
        # Presence only: strictly above the mean.
        return {pc for pc in range(12) if norm_c[pc] > 0.0}
    return {pc for pc in range(12) if norm_c[pc] >= min_relative * peak}


def _camelot_root(cam: str) -> int:
    return _CAMELOT_MAJOR.index(cam) if cam.endswith("B") else _CAMELOT_MINOR.index(cam)


def _triad_pitch_classes(cam: str) -> Set[int]:
    root = _camelot_root(cam)
    third = 4 if cam.endswith("B") else 3
    return {root, (root + third) % 12, (root + 7) % 12}


def _has_complete_triad(norm_c: Sequence[float], cam: str) -> bool:
    """True when all three tonic-triad pitch classes of `cam` are actually present."""
    return _triad_pitch_classes(cam) <= _salient_pitch_classes(
        norm_c, _TRIAD_COMPLETE_MIN_RELATIVE
    )


def _contained_triad_keys(
    norm_c: Sequence[float], cam_scores: Dict[str, Tuple[float, str]]
) -> List[str]:
    """
    Camelot keys whose tonic triad is fully present in a sparse, chord-like observation and whose
    template still explains a meaningful share of the harmony, strongest first.

    Returns every contained key, including both members of a relative major/minor pair, so callers
    can distinguish "two different keys" (genuinely ambiguous) from "A versus B unresolved"
    (same Camelot number, mode unknown).
    """
    salient = _salient_pitch_classes(norm_c)
    if not (3 <= len(salient) <= _TRIAD_CONTEXT_MAX_PCS):
        return []
    best_corr = max((corr for corr, _ in cam_scores.values()), default=0.0)
    if best_corr <= 0.0:
        return []
    contained = [
        cam
        for cam, (corr, _musical) in cam_scores.items()
        if corr >= best_corr * _TRIAD_COMPETITOR_MIN_SCORE_RATIO and _triad_pitch_classes(cam) <= salient
    ]
    return sorted(contained, key=lambda cam: -cam_scores[cam][0])


def _competing_triad_keys(
    norm_c: Sequence[float], cam_scores: Dict[str, Tuple[float, str]]
) -> List[str]:
    """Contained triads that imply *different* Camelot numbers (relative pairs are one position)."""
    contained = _contained_triad_keys(norm_c, cam_scores)
    numbers: Dict[int, str] = {}
    for cam in contained:
        numbers.setdefault(int(cam[:-1]), cam)
    return sorted(numbers.values()) if len(numbers) > 1 else []


def _relative_mode_pair(
    norm_c: Sequence[float], cam_scores: Dict[str, Tuple[float, str]]
) -> List[str]:
    """Both members of one relative major/minor pair, when the observation cannot separate them."""
    contained = _contained_triad_keys(norm_c, cam_scores)
    if len({int(cam[:-1]) for cam in contained}) != 1 or len(contained) < 2:
        return []
    return contained


def _score_chroma_to_camelot(
    win_chromas: List[List[float]],
    corroborating_keys: Optional[Sequence[str]] = None,
    embedded_key_hint: str = "",
) -> Tuple[str, str, str, str, float, float, bool]:
    """
    Match harmonic chroma against EDM & Krumhansl-Kessler templates across 1A..12B.
    - Promotes to `HIGH` ONLY when corroborated by an independent, reliable catalogue source (`corroborating_keys`)
      and NOT contradicted by an embedded key tag.
    - Embedded key tags (`embedded_key_hint`) are normalized to Camelot, recorded in provenance, and
      checked for disagreement, but NEVER automatically promote an acoustic key to `HIGH_LOCKED`.
    Returns (raw_musical_key, camelot_key, confidence, reason, best_corr, non_relative_margin, key_disagreement).
    """
    valid_chromas = [c for c in win_chromas if c and sum(c) > 0]
    if not valid_chromas:
        return "", "", "LOW", "insufficient tonal/harmonic frames (percussive or silent)", 0.0, 0.0, False

    total_c = [sum(c[pc] for c in valid_chromas) for pc in range(12)]
    norm_c = _normalize_vec12(total_c)

    # Best score per Camelot key across EDM & KK profiles
    cam_scores: Dict[str, Tuple[float, str]] = {}
    for cam, musical, _pname, tmpl in _ROTATED_KEY_TEMPLATES:
        corr = sum(norm_c[i] * tmpl[i] for i in range(12))
        prev = cam_scores.get(cam)
        if prev is None or corr > prev[0]:
            cam_scores[cam] = (corr, musical)

    ranked = sorted(cam_scores.items(), key=lambda kv: kv[1][0], reverse=True)
    best_cam, (best_corr, best_musical) = ranked[0]

    # Relative major/minor shares the same Camelot number (e.g. 8A <-> 8B).
    # Also measure separation from non-adjacent keys (>1 step away on the Camelot circle of fifths).
    best_num = int(best_cam[:-1])
    second_non_rel = next((sc for cam, (sc, _) in ranked[1:] if int(cam[:-1]) != best_num), 0.0)
    non_neighbor_sc = next(
        (
            sc
            for cam, (sc, _) in ranked[1:]
            if min(abs(int(cam[:-1]) - best_num), 12 - abs(int(cam[:-1]) - best_num)) > 1
        ),
        0.0,
    )
    direct_margin = best_corr - second_non_rel
    margin = best_corr - non_neighbor_sc

    # Check per-window key consistency (exact or relative/dominant harmonic neighbor)
    windows_agree = True
    if len(valid_chromas) >= 2:
        win_best_nums: List[int] = []
        for wc in valid_chromas:
            nwc = _normalize_vec12(wc)
            w_cam = max(
                _ROTATED_KEY_TEMPLATES,
                key=lambda item: sum(nwc[i] * item[3][i] for i in range(12)),
            )[0]
            win_best_nums.append(int(w_cam[:-1]))
        diff_circle = abs(win_best_nums[0] - win_best_nums[1])
        diff_circle = min(diff_circle, 12 - diff_circle)
        if diff_circle > 1:
            windows_agree = False

    norm_refs = {normalize_key_to_camelot(k) for k in (corroborating_keys or []) if is_valid_camelot(normalize_key_to_camelot(k))}
    emb_cam = normalize_key_to_camelot(embedded_key_hint) if embedded_key_hint else ""
    if not is_valid_camelot(emb_cam):
        emb_cam = ""

    if emb_cam and emb_cam != best_cam:
        return (
            best_musical,
            best_cam,
            "LOW",
            f"disagrees with embedded key tag (embedded={emb_cam} vs acoustic={best_cam}); flagged for review",
            best_corr,
            margin,
            True,
        )

    if norm_refs and best_cam not in norm_refs:
        return (
            best_musical,
            best_cam,
            "LOW",
            f"conflicts with independent reference key ({','.join(sorted(norm_refs))}); retained in acoustic_analyses for review",
            best_corr,
            margin,
            True,
        )

    if best_cam in norm_refs and best_corr >= 0.58 and direct_margin >= 0.02 and margin >= 0.08:
        emb_suffix = f"; agrees with embedded tag {emb_cam}" if emb_cam == best_cam else ""
        return (
            best_musical,
            best_cam,
            "HIGH",
            f"local acoustic key corroborated by independent reliable metadata (r={best_corr:.2f}, margin={margin:.2f}){emb_suffix}",
            best_corr,
            margin,
            False,
        )

    # --- Competing harmonic interpretations (v2.0.6.4) ------------------------------------------
    # Reached only without independent corroboration. Sparse harmony that fits more than one complete
    # triad, or that fits none, cannot establish a track key: it is held at LOW for review instead of
    # being promoted, and it is never silently rewritten to the "obvious" root.
    if not _has_complete_triad(norm_c, best_cam):
        return (
            best_musical,
            best_cam,
            "LOW",
            f"mode undetermined: observed harmony has no complete triad for {best_cam} "
            f"(r={best_corr:.2f}, margin={margin:.2f}); retained for review",
            best_corr,
            margin,
            False,
        )
    competing = _competing_triad_keys(norm_c, cam_scores)
    if competing:
        return (
            best_musical,
            best_cam,
            "LOW",
            f"ambiguous harmony fits multiple keys ({', '.join(competing)}; best={best_cam}, "
            f"r={best_corr:.2f}, win_agree={windows_agree}); no track key asserted, retained for review",
            best_corr,
            margin,
            False,
        )
    # The relative major/minor pair shares a Camelot number, but that is not evidence that A versus B
    # is known: C6 and Am7 are the same pitch set. Keep the proposal (the wheel position is solid)
    # while making the mode uncertainty explicit and capping it below HIGH.
    mode_pair = _relative_mode_pair(norm_c, cam_scores)
    if mode_pair:
        return (
            best_musical,
            best_cam,
            "MEDIUM",
            f"{_MODE_AMBIGUOUS_MARKER} ({'/'.join(mode_pair)}; best={best_cam}, "
            f"r={best_corr:.2f}, margin={margin:.2f}); key position proposed for review, mode unconfirmed",
            best_corr,
            margin,
            False,
        )

    # --- Standalone (uncorroborated) certainty tiers (v2.0.6.4) -------------------------------
    # Calibrated against synthesised reference triads in tests/test_v2064_acoustic_key_and_tempo.py:
    #   clean / kick-overlaid material   r ~0.85-0.91, margin ~0.27-0.32
    #   noise-degraded, correct key      r ~0.66-0.77, margin ~0.10-0.19
    #   genuinely ambiguous material     r ~0.41-0.49 or margin ~0.01-0.08
    # HIGH therefore sits far above the degraded band, and MEDIUM admits only material that still
    # reproduces the correct key. A single window can never reach HIGH (no cross-window agreement),
    # and an embedded tag that merely agrees never promotes a weak standalone estimate.
    standalone_windows = len(valid_chromas)
    if (
        standalone_windows >= 2
        and windows_agree
        and best_corr >= 0.80
        and direct_margin >= 0.04
        and margin >= 0.22
    ):
        emb_suffix = f"; agrees with embedded tag {emb_cam}" if emb_cam == best_cam else ""
        return (
            best_musical,
            best_cam,
            "HIGH",
            f"standalone local acoustic key meets high-certainty gate (r={best_corr:.2f}, margin={margin:.2f}, windows={standalone_windows}){emb_suffix}",
            best_corr,
            margin,
            False,
        )

    medium_gate = (
        standalone_windows >= 2
        and windows_agree
        and best_corr >= 0.66
        and direct_margin >= 0.02
        and margin >= 0.10
    ) or (
        standalone_windows == 1
        and best_corr >= 0.80
        and direct_margin >= 0.04
        and margin >= 0.22
    )
    if medium_gate:
        return (
            best_musical,
            best_cam,
            "MEDIUM",
            f"standalone local acoustic key meets medium-certainty gate (r={best_corr:.2f}, margin={margin:.2f}, windows={standalone_windows})",
            best_corr,
            margin,
            False,
        )

    if emb_cam and emb_cam == best_cam:
        return (
            best_musical,
            best_cam,
            "LOW",
            f"agrees with unverified embedded key tag ({emb_cam}; r={best_corr:.2f}, margin={margin:.2f}) but standalone evidence is below the medium certainty gate; retained for review",
            best_corr,
            margin,
            False,
        )

    return (
        best_musical,
        best_cam,
        "LOW",
        f"provisional acoustic key below standalone certainty gate (r={best_corr:.2f}, margin={margin:.2f}, win_agree={windows_agree})",
        best_corr,
        margin,
        False,
    )


# ---------------------------------------------------------------------------
# Public Entry Points: Analyze PCM Windows, Local File, or Bounded Drive Stream
# ---------------------------------------------------------------------------

def _flac_meta_to_track_metadata(flac_meta: Dict[str, Any], version_id: str) -> Any:
    """Convert parsed FLAC `STREAMINFO` + `VORBIS_COMMENT` metadata into `TrackMetadata` (0 cover-art bytes read)."""
    from ..models import TrackMetadata
    from .audio import _normalize_isrc
    from .matcher import identity_components_complete, is_placeholder_identity_component, normalize_bpm_str

    si = flac_meta["streaminfo"]
    vt = flac_meta.get("vorbis_tags") or {}
    raw_artist = vt.get("artist") or vt.get("albumartist") or vt.get("author") or ""
    raw_title = vt.get("title") or ""
    raw_isrc = vt.get("isrc") or ""
    raw_bpm = vt.get("bpm") or vt.get("tbpm") or vt.get("tempo") or ""
    raw_key = vt.get("initialkey") or vt.get("key") or vt.get("tkey") or ""
    raw_genre = vt.get("genre") or ""

    norm_bpm = normalize_bpm_str(raw_bpm)
    norm_key = normalize_key_to_camelot(raw_key)
    norm_isrc = _normalize_isrc(raw_isrc)
    # Same placeholder policy as core/audio.py: raw tags stay in raw_* for provenance, but a
    # placeholder never counts as a verified embedded identity component.
    artist_identity = "" if is_placeholder_identity_component(raw_artist) else raw_artist
    title_identity = "" if is_placeholder_identity_component(raw_title) else raw_title
    has_full = identity_components_complete(artist_identity, title_identity)
    origin = "embedded" if (raw_artist or raw_title or norm_isrc or norm_bpm or norm_key or raw_genre) else "unresolved"
    conf = "verified_embedded" if has_full else "unresolved"

    return TrackMetadata(
        version=version_id,
        artist=artist_identity,
        title=title_identity,
        duration=float(si.get("duration") or 0.0),
        isrc=norm_isrc,
        embedded_bpm=norm_bpm or raw_bpm,
        embedded_key=norm_key if is_valid_camelot(norm_key) else raw_key,
        embedded_genre=raw_genre,
        identity_origin=origin,
        raw_artist=raw_artist,
        raw_title=raw_title,
        raw_bpm=raw_bpm,
        raw_key=raw_key,
        raw_genre=raw_genre,
        raw_isrc=raw_isrc,
        identity_confidence=conf,
        audio_format="FLAC",
    )


class _HeaderCapStream(io.RawIOBase):
    """Wrap an open seekable stream with a strict `max_new_bytes` cap for `64–128 KiB` header tag inspection."""

    def __init__(self, inner: BinaryIO, budget: Any, max_new_bytes: int = 131072):
        super().__init__()
        self._inner = inner
        self._budget = budget
        self._start_used = int(getattr(budget, "bytes_used", 0))
        self._cap = max(16384, int(max_new_bytes))

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._inner.tell()

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        return self._inner.seek(offset, whence)

    def read(self, size: int = -1) -> bytes:
        from ..services.range_reader import PerFileRangeCapError

        spent = int(getattr(self._budget, "bytes_used", 0)) - self._start_used
        if spent >= self._cap:
            raise PerFileRangeCapError(f"Header hydration cap reached ({spent} / {self._cap} bytes)")
        want = self._cap - spent if (size is None or size < 0) else min(int(size), self._cap - spent)
        return self._inner.read(want)

    def readinto(self, b: bytearray) -> int:
        data = self.read(len(b))
        n = len(data)
        b[:n] = data
        return n


def analyze_pcm_windows(
    windows: List[array.array],
    *,
    file_id: str = "",
    content_version: str = "",
    decode_method: str = "pcm",
    bytes_transferred: int = 0,
    range_requests: int = 0,
    hydration_bytes: int = 0,
    parent_genre: str = "",
    subgenre: str = "",
    corroborating_bpms: Optional[Sequence[float]] = None,
    corroborating_keys: Optional[Sequence[str]] = None,
    embedded_bpm_hint: Optional[float] = None,
    embedded_key_hint: str = "",
    hydrated_metadata: Optional[Any] = None,
    hydrated_recognized: bool = False,
    started_mono: Optional[float] = None,
) -> AcousticAnalysisResult:
    """Run acoustic BPM + Camelot key DSP over 1 or more mono 11025 Hz float windows."""
    t0 = started_mono if started_mono is not None else time.monotonic()
    total_samples = sum(len(w) for w in windows)
    secs = total_samples / float(TARGET_SR)
    emb_b_str = f"{float(embedded_bpm_hint):g}" if (embedded_bpm_hint is not None and is_valid_bpm(embedded_bpm_hint)) else ""
    emb_k_norm = normalize_key_to_camelot(embedded_key_hint) if embedded_key_hint else ""
    if not is_valid_camelot(emb_k_norm):
        emb_k_norm = ""

    if not windows or secs < MIN_VALID_SECONDS:
        return AcousticAnalysisResult(
            file_id=file_id,
            content_version=content_version,
            status="insufficient_audio",
            seconds_analyzed=secs,
            windows_analyzed=len(windows),
            bytes_transferred=bytes_transferred,
            analysis_ms=(time.monotonic() - t0) * 1000.0,
            decode_method=decode_method,
            bpm_reason="audio clip shorter than minimum analysis threshold",
            key_reason="audio clip shorter than minimum analysis threshold",
            range_requests=range_requests,
            hydration_bytes=hydration_bytes,
            embedded_bpm_ref=emb_b_str,
            embedded_key_ref=emb_k_norm,
            hydrated_metadata=hydrated_metadata,
            hydrated_recognized=hydrated_recognized,
        )

    win_envs: List[Tuple[List[float], float]] = []
    win_scores: List[Dict[float, float]] = []
    win_peaks: List[float] = []
    win_proms: List[float] = []
    win_chromas: List[List[float]] = []

    for w in windows:
        env, env_sr = _compute_onset_envelope(w)
        win_envs.append((env, env_sr))
        sc_map, w_peak, w_prom = _estimate_window_bpm_scores(env, env_sr)
        win_scores.append(sc_map or {})
        if sc_map:
            win_peaks.append(w_peak)
            win_proms.append(w_prom)
        else:
            win_peaks.append(0.0)
            win_proms.append(0.0)
        wc = _window_harmonic_chroma(w)
        if wc is not None:
            win_chromas.append(wc)

    consensus_idx, bd_count, c_spread = _find_consensus_window_group(win_peaks, win_proms, win_scores)
    agreeing_count = len(consensus_idx) if (len(consensus_idx) >= 2 or (len(windows) == 1 and len(consensus_idx) == 1)) else (1 if any(win_scores) else 0)
    score_indices = consensus_idx if consensus_idx else [i for i, sc in enumerate(win_scores) if sc]
    combined_bpm_scores: Dict[float, float] = {}
    if score_indices:
        denom = float(len(score_indices))
        for idx in score_indices:
            for b_val, sc in win_scores[idx].items():
                combined_bpm_scores[b_val] = combined_bpm_scores.get(b_val, 0.0) + sc / denom

    raw_b, final_b, oct_corr, b_conf, b_rsn, b_prom, b_spread, b_disagree, alt_tempos = _resolve_tempo_and_octave(
        combined_bpm_scores,
        win_peaks,
        win_proms,
        parent_genre=parent_genre,
        subgenre=subgenre,
        corroborating_bpms=corroborating_bpms,
        embedded_bpm_hint=embedded_bpm_hint,
        total_windows=len(windows),
        agreeing_windows=agreeing_count,
        breakdown_windows=bd_count,
        consensus_spread=c_spread,
        consensus_envs=[win_envs[i] for i in score_indices] if score_indices else None,
    )
    raw_k, cam_k, k_conf, k_rsn, k_corr, k_margin, k_disagree = _score_chroma_to_camelot(
        win_chromas,
        corroborating_keys=corroborating_keys,
        embedded_key_hint=embedded_key_hint,
    )

    return AcousticAnalysisResult(
        file_id=file_id,
        content_version=content_version,
        status="completed",
        raw_bpm=raw_b,
        bpm=final_b,
        bpm_confidence=b_conf,
        bpm_reason=b_rsn,
        octave_corrected=oct_corr,
        bpm_prominence=b_prom,
        bpm_window_spread=b_spread,
        raw_key=raw_k,
        key=cam_k,
        key_confidence=k_conf,
        key_reason=k_rsn,
        key_correlation=k_corr,
        key_margin=k_margin,
        seconds_analyzed=secs,
        windows_analyzed=len(windows),
        bytes_transferred=bytes_transferred,
        analysis_ms=(time.monotonic() - t0) * 1000.0,
        decode_method=decode_method,
        range_requests=range_requests,
        hydration_bytes=hydration_bytes,
        embedded_bpm_ref=emb_b_str,
        embedded_key_ref=emb_k_norm,
        bpm_disagreement=b_disagree,
        key_disagreement=k_disagree,
        key_mode_ambiguous=_MODE_AMBIGUOUS_MARKER in k_rsn,
        window_peaks=[round(p, 2) for p in win_peaks if p > 0.0],
        agreeing_windows=agreeing_count,
        breakdown_windows=bd_count,
        alternate_tempos=alt_tempos,
        hydrated_metadata=hydrated_metadata,
        hydrated_recognized=hydrated_recognized,
    )


def analyze_local_audio_file(
    file_path: Path,
    *,
    file_id: str = "",
    content_version: str = "",
    parent_genre: str = "",
    subgenre: str = "",
    corroborating_bpms: Optional[Sequence[float]] = None,
    corroborating_keys: Optional[Sequence[str]] = None,
    embedded_bpm_hint: Optional[float] = None,
    embedded_key_hint: str = "",
) -> AcousticAnalysisResult:
    """Analyze a local WAV/FLAC/MP3/M4A/AIFF file."""
    t0 = time.monotonic()
    fid = file_id or file_path.name
    try:
        fsize = file_path.stat().st_size
        with file_path.open("rb") as fh:
            wav_res = extract_wav_windows_from_stream(fh)
            flac_res = extract_flac_windows_from_stream(fh, known_size=fsize) if wav_res is None else None
        if wav_res is not None:
            windows, method = wav_res
        elif flac_res is not None:
            windows, method, _ = flac_res
        else:
            windows, method = decode_compressed_via_ffmpeg(file_path)
        return analyze_pcm_windows(
            windows,
            file_id=fid,
            content_version=content_version,
            decode_method=method,
            bytes_transferred=0,
            parent_genre=parent_genre,
            subgenre=subgenre,
            corroborating_bpms=corroborating_bpms,
            corroborating_keys=corroborating_keys,
            embedded_bpm_hint=embedded_bpm_hint,
            embedded_key_hint=embedded_key_hint,
            started_mono=t0,
        )
    except Exception as exc:
        return AcousticAnalysisResult(
            file_id=fid,
            content_version=content_version,
            status="decode_error",
            analysis_ms=(time.monotonic() - t0) * 1000.0,
            error_text=str(exc),
        )


def analyze_drive_track_ranged(
    track: Track,
    drive_service: Any,
    budget: Any,
    *,
    max_file_bytes: int = 10 * 1024 * 1024,
    parent_genre: str = "",
    subgenre: str = "",
    corroborating_bpms: Optional[Sequence[float]] = None,
    corroborating_keys: Optional[Sequence[str]] = None,
    embedded_bpm_hint: Optional[float] = None,
    embedded_key_hint: str = "",
    hydrate_header: bool = False,
    header_cap_bytes: int = 131072,
) -> AcousticAnalysisResult:
    """
    Analyze a Google Drive audio track via bounded HTTP 206 Range reads (zero full-file downloads!),
    optionally pairing `64–128 KiB` header tag hydration on the SAME open stream (0 redundant requests!):
    - Header metadata block (`64 KiB` block_size, capped at `header_cap_bytes`): 1–2 Range requests.
    - For FLAC: seeks around 35% and 65% of duration via validated `SEEKTABLE` or RFC 9639 `CRC-8` frame-sync (~4–5 MiB total, ~3–4 Range requests).
    - For RIFF WAVE: seeks directly to 30% and 60% PCM offsets (~5–8 MiB total, ~3 Range requests).
    - For AIFF/MP3/M4A/OGG: reads bounded prefix via Range and decodes via `ffmpeg`.
    """
    from .audio import extract_embedded_tags_from_stream
    from ..services.range_reader import PerFileRangeCapError

    t0 = time.monotonic()
    ver = track.metadata.version or track.md5 or track.modified_time or ""
    before_used = int(getattr(budget, "bytes_used", 0))
    ext = Path(track.name or "").suffix.lower().lstrip(".")
    # Use 64 KiB metadata block size when seekable window readers (`flac`/`wav`) or header hydration are active,
    # since large audio windows use single-request `read_contiguous_range(...)` directly!
    ranged_block_size = 65536 if (ext in ("flac", "wav") or hydrate_header) else 524288

    try:
        stream = drive_service.open_range_reader(
            file_id=track.file_id,
            budget=budget,
            known_size=track.size,
            expected_md5=track.md5,
            block_size=ranged_block_size,
            max_file_bytes=max_file_bytes,
        )
    except TypeError:
        stream = drive_service.open_range_reader(
            file_id=track.file_id,
            budget=budget,
            known_size=track.size,
            expected_md5=track.md5,
            max_file_bytes=max_file_bytes,
        )

    hyd_meta = None
    hyd_recognized = False
    hyd_bytes = 0
    eff_emb_bpm = embedded_bpm_hint
    eff_emb_key = embedded_key_hint
    preparsed_flac: Optional[Dict[str, Any]] = None

    try:
        # Step 1: Optional combined bounded header hydration (64-128 KiB) sharing Block 0 with acoustic seeker!
        if ext == "flac":
            preparsed_flac = inspect_flac_stream_metadata(stream, known_size=int(track.size or 0), parse_vorbis=True)
            if hydrate_header and preparsed_flac is not None:
                hyd_meta = _flac_meta_to_track_metadata(preparsed_flac, ver)
                hyd_recognized = True
                hyd_bytes = int(getattr(budget, "bytes_used", 0)) - before_used
        elif hydrate_header:
            try:
                capped_view = io.BufferedReader(_HeaderCapStream(stream, budget, max_new_bytes=header_cap_bytes), buffer_size=65536)
                hyd_meta, hyd_recognized = extract_embedded_tags_from_stream(capped_view, filename=track.name, version_id=ver)
            except PerFileRangeCapError:
                hyd_meta, hyd_recognized = None, False
            hyd_bytes = int(getattr(budget, "bytes_used", 0)) - before_used

        if hyd_meta is not None:
            if eff_emb_bpm is None and getattr(hyd_meta, "embedded_bpm", ""):
                try:
                    cand_eb = float(hyd_meta.embedded_bpm)
                    if is_valid_bpm(cand_eb):
                        eff_emb_bpm = cand_eb
                except ValueError:
                    pass
            if not eff_emb_key and getattr(hyd_meta, "embedded_key", ""):
                eff_emb_key = str(hyd_meta.embedded_key)

        # Step 2: Format-specific bounded window extraction reusing the same open stream
        if ext == "wav":
            pcm_cap = max(1048576, max_file_bytes - max(hyd_bytes, ranged_block_size) - 262144)
            wav_res = extract_wav_windows_from_stream(stream, max_pcm_bytes=pcm_cap)
            if wav_res is not None:
                windows, method = wav_res
                spent = int(getattr(budget, "bytes_used", 0)) - before_used
                reqs = _stream_range_requests(stream)
                return analyze_pcm_windows(
                    windows,
                    file_id=track.file_id,
                    content_version=ver,
                    decode_method=method,
                    bytes_transferred=spent,
                    range_requests=reqs,
                    hydration_bytes=hyd_bytes,
                    parent_genre=parent_genre,
                    subgenre=subgenre,
                    corroborating_bpms=corroborating_bpms,
                    corroborating_keys=corroborating_keys,
                    embedded_bpm_hint=eff_emb_bpm,
                    embedded_key_hint=eff_emb_key,
                    hydrated_metadata=hyd_meta,
                    hydrated_recognized=hyd_recognized,
                    started_mono=t0,
                )

        if ext == "flac" and preparsed_flac is not None:
            flac_cap = max(524288, max_file_bytes - max(hyd_bytes, ranged_block_size) - 131072)
            flac_res = extract_flac_windows_from_stream(
                stream,
                known_size=int(track.size or 0),
                max_audio_bytes=flac_cap,
                preparsed_meta=preparsed_flac,
            )
            if flac_res is not None:
                windows, method, _ = flac_res
                spent = int(getattr(budget, "bytes_used", 0)) - before_used
                reqs = _stream_range_requests(stream)
                if not windows:
                    return AcousticAnalysisResult(
                        file_id=track.file_id,
                        content_version=ver,
                        status="insufficient_audio" if method == "flac_short_insufficient" else "decode_error",
                        bytes_transferred=spent,
                        range_requests=reqs,
                        hydration_bytes=hyd_bytes,
                        analysis_ms=(time.monotonic() - t0) * 1000.0,
                        decode_method=method,
                        error_text=f"FLAC ranged extraction returned 0 valid windows ({method})",
                        hydrated_metadata=hyd_meta,
                        hydrated_recognized=hyd_recognized,
                    )
                return analyze_pcm_windows(
                    windows,
                    file_id=track.file_id,
                    content_version=ver,
                    decode_method=method,
                    bytes_transferred=spent,
                    range_requests=reqs,
                    hydration_bytes=hyd_bytes,
                    parent_genre=parent_genre,
                    subgenre=subgenre,
                    corroborating_bpms=corroborating_bpms,
                    corroborating_keys=corroborating_keys,
                    embedded_bpm_hint=eff_emb_bpm,
                    embedded_key_hint=eff_emb_key,
                    hydrated_metadata=hyd_meta,
                    hydrated_recognized=hyd_recognized,
                    started_mono=t0,
                )

        # AIFF / MP3 / M4A / OGG (or unrecognized header): bounded prefix via single contiguous Range read
        already_file_spent = int(getattr(budget, "bytes_used", 0)) - before_used
        cap = max(262144, max_file_bytes - already_file_spent - ranged_block_size)
        if track.size and track.size > 0:
            cap = min(cap, int(track.size))
        prefix_bytes = _read_stream_window(stream, 0, cap)
        reqs = _stream_range_requests(stream)
    except PerFileRangeCapError as exc:
        spent = int(getattr(budget, "bytes_used", 0)) - before_used
        reqs = _stream_range_requests(stream)
        return AcousticAnalysisResult(
            file_id=track.file_id,
            content_version=ver,
            status="range_cap_exceeded",
            bytes_transferred=spent,
            range_requests=reqs,
            hydration_bytes=hyd_bytes,
            analysis_ms=(time.monotonic() - t0) * 1000.0,
            error_text=str(exc),
            hydrated_metadata=hyd_meta,
            hydrated_recognized=hyd_recognized,
        )
    finally:
        stream.close()

    spent = int(getattr(budget, "bytes_used", 0)) - before_used
    windows, method = decode_compressed_via_ffmpeg(prefix_bytes)
    if not windows:
        return AcousticAnalysisResult(
            file_id=track.file_id,
            content_version=ver,
            status="decode_error",
            bytes_transferred=spent,
            range_requests=reqs,
            hydration_bytes=hyd_bytes,
            analysis_ms=(time.monotonic() - t0) * 1000.0,
            decode_method=method,
            error_text=f"Unable to decode bounded ranged stream ({method})",
            hydrated_metadata=hyd_meta,
            hydrated_recognized=hyd_recognized,
        )
    return analyze_pcm_windows(
        windows,
        file_id=track.file_id,
        content_version=ver,
        decode_method=method,
        bytes_transferred=spent,
        range_requests=reqs,
        hydration_bytes=hyd_bytes,
        parent_genre=parent_genre,
        subgenre=subgenre,
        corroborating_bpms=corroborating_bpms,
        corroborating_keys=corroborating_keys,
        embedded_bpm_hint=eff_emb_bpm,
        embedded_key_hint=eff_emb_key,
        hydrated_metadata=hyd_meta,
        hydrated_recognized=hyd_recognized,
        started_mono=t0,
    )
