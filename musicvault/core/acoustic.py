"""
First-party local acoustic BPM and Camelot musical key analyzer (`v2.0.6`).

Features:
- Zero third-party API calls and zero `TERMS_HOLD` restrictions (`source_family = "local_acoustic"`).
- Pure Python stdlib DSP engine (with optional `ffmpeg` pipe decoding for FLAC/MP3/M4A/AIFF/Ogg and
  native bounded HTTP Range RIFF/WAVE PCM seeking so uncompressed 60 MiB WAVs require only ~5-6 MiB).
- Dual-window sampling (around 32% and 62% of track duration) to target main sections/drops and
  validate inter-window stability while avoiding intro/outro silence or beatless breakdowns.
- Multi-band onset-flux autocorrelation + harmonic comb tempogram (`60..215 BPM`) with genre-aware
  and pulse-density-aware half-time / double-time (`0.5x / 2.0x`) correction (respecting `Slowtempo`).
- Harmonic-percussive-filtered 12-bin pitch-class chroma (`2.69 Hz` bin resolution, `C2..B6`) scored
  against Krumhansl-Kessler and EDM/Sha'ath tonal profiles (`1A..12B` Camelot) with strict confidence
  gating so uncertain/percussive-only estimates remain `LOW` internal hints rather than polluting `Tracks`.
"""
from __future__ import annotations

import array
import io
import math
import shutil
import struct
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Dict, List, Optional, Sequence, Tuple

from ..models import Candidate, Track
from .matcher import format_display_bpm, is_valid_bpm, is_valid_camelot, normalize_key_to_camelot

TARGET_SR = 11025
WINDOW_SECONDS = 18.0
MIN_VALID_SECONDS = 10.0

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


@dataclass
class AcousticAnalysisResult:
    """Complete structured outcome of first-party local acoustic analysis."""
    file_id: str
    content_version: str = ""
    status: str = "completed"  # 'completed', 'insufficient_audio', 'decode_error'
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
        }

    def to_candidate(self, track: Track) -> Optional[Candidate]:
        """
        Convert validated acoustic measurements into a first-party Candidate:
        - BPM: `HIGH` and `MEDIUM` validated results are promoted; `LOW`/conflicting results stay internal.
        - Musical Key: ONLY corroborated `HIGH` confidence results are promoted to Candidate/`Tracks`;
          standalone, uncorroborated acoustic keys remain retained in `acoustic_analyses` for future corroboration.
        """
        use_bpm = float(self.bpm) if (self.bpm is not None and self.bpm_confidence in ("HIGH", "MEDIUM")) else None
        use_key = self.key if (self.key and self.key_confidence == "HIGH") else None
        if use_bpm is None and use_key is None:
            return None
        ver = self.content_version or track.metadata.version or track.md5 or track.modified_time or ""
        v_status = "ISRC supported" if (track.metadata.isrc or "").strip() else "Duration supported"
        artists = [track.metadata.artist] if track.metadata.artist else []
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
                "raw_key": self.raw_key,
                "key_confidence": self.key_confidence,
                "key_correlation": round(self.key_correlation, 4),
                "key_margin": round(self.key_margin, 4),
                "decode_method": self.decode_method,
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
_BIN_TO_PC_WEIGHTS: List[Tuple[int, int, float]] = []
for _b in range(22, 760):  # ~59 Hz (B1) .. ~2045 Hz (C7)
    _freq = _b * _CHROMA_SR / _FFT_N
    if _freq < 61.7 or _freq > 1980.0:
        continue
    _midi_f = 69.0 + 12.0 * math.log2(_freq / 440.0)
    _nearest_m = round(_midi_f)
    _dev = abs(_midi_f - _nearest_m)
    if _dev <= 0.42:
        # Emphasize bass/low-mid tonic fundamentals (62..330 Hz) + mid harmonic triad (330..880 Hz)
        _tune_w = math.cos(_dev * math.pi / 0.84) ** 2
        _reg_w = 1.28 if 62.0 <= _freq <= 260.0 else (1.0 if _freq <= 880.0 else 0.65)
        _BIN_TO_PC_WEIGHTS.append((_b, int(_nearest_m) % 12, _tune_w * _reg_w))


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
    Seek directly into RIFF WAVE `fmt ` + `data` chunks and read 1 or 2 analysis windows
    (30% and 60% of track duration) without downloading full uncompressed audio!
    Adapts window length automatically for high-bitrate (24-bit 48/96 kHz, 32-bit float) masters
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
    single_window_only = False
    if max_pcm_bytes is not None and max_pcm_bytes > 0:
        two_win_sec = (max_pcm_bytes * 0.5) / float(byte_rate)
        if two_win_sec >= 11.5:
            eff_win_sec = min(eff_win_sec, two_win_sec)
        else:
            single_window_only = True
            eff_win_sec = min(eff_win_sec, max(MIN_VALID_SECONDS, max_pcm_bytes / float(byte_rate)))

    windows: List[array.array] = []
    if single_window_only or total_sec <= eff_win_sec * 2.2:
        dur_take = min(total_sec, eff_win_sec * (1.0 if single_window_only else 1.6))
        if max_pcm_bytes is not None and max_pcm_bytes > 0:
            dur_take = min(dur_take, max_pcm_bytes / float(byte_rate))
        start_s = max(0.0, (total_sec - dur_take) * 0.5)
        anchors = [(start_s, dur_take)]
    else:
        anchors = [
            (total_sec * 0.30, eff_win_sec),
            (total_sec * 0.60, eff_win_sec),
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
        stream.seek(byte_pos, io.SEEK_SET)
        raw_chunk = stream.read(read_len)
        mono = _decode_pcm_bytes_to_mono_11025(raw_chunk, sr, n_ch, bps, audio_fmt)
        if len(mono) >= int(MIN_VALID_SECONDS * TARGET_SR * 0.5):
            windows.append(mono)
    return windows, "wav_ranged_pcm"


def decode_compressed_via_ffmpeg(
    audio_bytes_or_path: bytes | Path,
    ffmpeg_bin: Optional[str] = None,
    window_seconds: float = WINDOW_SECONDS,
) -> Tuple[List[array.array], str]:
    """Decode compressed audio (FLAC, MP3, M4A, AIFF, OGG) via ffmpeg into mono 11025 Hz windows."""
    ff = ffmpeg_bin or shutil.which("ffmpeg") or "/usr/local/bin/ffmpeg"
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


def _resolve_tempo_and_octave(
    combined_scores: Dict[float, float],
    win_peaks: List[float],
    win_proms: List[float],
    *,
    parent_genre: str = "",
    subgenre: str = "",
    corroborating_bpms: Optional[Sequence[float]] = None,
) -> Tuple[Optional[float], Optional[int], bool, str, str, float, Optional[float]]:
    """
    Resolve raw tempo peak, apply half-time/double-time correction safely, and calibrate confidence.
    Returns (raw_bpm, final_int_bpm, octave_corrected, confidence, reason, prominence, window_spread).
    """
    if not combined_scores:
        return None, None, False, "LOW", "insufficient rhythmic onset energy", 0.0, None

    vals = list(combined_scores.values())
    mean_s = sum(vals) / len(vals)
    raw_peak = max(combined_scores, key=combined_scores.__getitem__)
    prom = _harmonic_excluded_prominence(combined_scores, raw_peak)

    # Compute inter-window tempo spread (allowing exact 2x/0.5x octave relation across windows)
    win_spread: Optional[float] = None
    octave_consistent_windows = True
    if len(win_peaks) >= 2:
        p0, p1 = win_peaks[0], win_peaks[1]
        direct_diff = abs(p0 - p1)
        oct_diff = min(abs(p0 * 2.0 - p1), abs(p0 - p1 * 2.0))
        win_spread = min(direct_diff, oct_diff)
        if win_spread > 2.5:
            octave_consistent_windows = False

    if prom < 1.85 or max(combined_scores.values()) < 0.09:
        return round(raw_peak, 2), int(round(raw_peak)), False, "LOW", f"weak rhythmic periodicity (z={prom:.2f})", prom, win_spread

    if not octave_consistent_windows:
        return (
            round(raw_peak, 2),
            int(round(raw_peak)),
            False,
            "LOW",
            f"tempo varies across track sections (spread={win_spread:.1f} BPM)",
            prom,
            win_spread,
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

    # 1. Check genre / subgenre tempo band prior (never doubling Slowtempo!)
    band = _SUBGENRE_TEMPO_BANDS.get(subgenre) or _GENRE_TEMPO_BANDS.get(parent_genre)
    if subgenre == "Slowtempo":
        if 140.0 <= chosen_bpm <= 215.0:
            half_b, half_sc = _score_near(chosen_bpm * 0.5)
            if half_sc >= combined_scores[chosen_bpm] * 0.55 and 70.0 <= half_b <= 115.0:
                chosen_bpm = half_b
                octave_corrected = True
                octave_note = "half-time Slowtempo preserved"
    elif band is not None:
        lo_b, hi_b = band
        if chosen_bpm < lo_b and lo_b <= chosen_bpm * 2.0 <= hi_b + 4.0:
            dbl_b, dbl_sc = _score_near(chosen_bpm * 2.0)
            if dbl_sc >= max(mean_s, combined_scores[chosen_bpm] * 0.32):
                chosen_bpm = dbl_b
                octave_corrected = True
                octave_note = f"2x octave-corrected into {subgenre or parent_genre} tempo band"
        elif chosen_bpm > hi_b and lo_b - 4.0 <= chosen_bpm * 0.5 <= hi_b:
            hlf_b, hlf_sc = _score_near(chosen_bpm * 0.5)
            if hlf_sc >= combined_scores[chosen_bpm] * 0.58:
                chosen_bpm = hlf_b
                octave_corrected = True
                octave_note = f"0.5x octave-corrected into {subgenre or parent_genre} tempo band"

    # 2. Check independent corroborating BPMs (embedded DJ tag or catalogue BPM) for octave, exact match, or conflict
    corroborated = False
    valid_refs = [float(r) for r in (corroborating_bpms or []) if is_valid_bpm(r)]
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

    # 3. Unassisted electronic pulse-density check when genre is unknown and raw peak is 70..96 BPM
    if not octave_corrected and not band and subgenre != "Slowtempo" and 70.0 <= chosen_bpm <= 96.0:
        dbl_b, dbl_sc = _score_near(chosen_bpm * 2.0)
        if dbl_sc >= combined_scores[chosen_bpm] * 0.90:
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
        return round(raw_peak, 2), None, octave_corrected, "LOW", "out-of-bounds tempo", prom, win_spread

    # Flag non-octave conflicts against independent reference BPMs for human review
    if valid_refs and not ref_octave_compatible:
        return (
            round(raw_peak, 2),
            final_int,
            octave_corrected,
            "LOW",
            f"conflicts with independent reference BPM ({valid_refs[0]:g}); flagged for review",
            prom,
            win_spread,
        )

    oct_suffix = f" ({octave_note}; raw={raw_peak:.1f})" if octave_corrected else ""
    if corroborated and prom >= 2.1:
        return (
            round(raw_peak, 2),
            final_int,
            octave_corrected,
            "HIGH",
            f"local acoustic BPM corroborated by independent metadata (z={prom:.2f}){oct_suffix}",
            prom,
            win_spread,
        )
    if prom >= 2.05 and max(combined_scores.values()) >= 0.12 and (win_spread is None or win_spread <= 1.5) and min(win_proms or [prom]) >= 1.85:
        return (
            round(raw_peak, 2),
            final_int,
            octave_corrected,
            "MEDIUM",
            f"first-party local acoustic tempo verified across windows (z={prom:.2f}){oct_suffix}",
            prom,
            win_spread,
        )
    return (
        round(raw_peak, 2),
        final_int,
        octave_corrected,
        "LOW",
        f"provisional acoustic tempo below standalone certainty threshold (z={prom:.2f}){oct_suffix}",
        prom,
        win_spread,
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

    chroma_acc = [0.0] * 12
    tonal_frames = 0
    for t_i in range(len(spectra)):
        s_prev = spectra[max(0, t_i - 1)]
        s_cur = spectra[t_i]
        s_next = spectra[min(len(spectra) - 1, t_i + 1)]

        frame_pc = [0.0] * 12
        for b_idx, pc, w in _BIN_TO_PC_WEIGHTS:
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


def _score_chroma_to_camelot(
    win_chromas: List[List[float]],
    corroborating_keys: Optional[Sequence[str]] = None,
) -> Tuple[str, str, str, str, float, float]:
    """
    Match harmonic chroma against EDM & Krumhansl-Kessler templates across 1A..12B.
    Returns (raw_musical_key, camelot_key, confidence, reason, best_corr, non_relative_margin).
    """
    valid_chromas = [c for c in win_chromas if c and sum(c) > 0]
    if not valid_chromas:
        return "", "", "LOW", "insufficient tonal/harmonic frames (percussive or silent)", 0.0, 0.0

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
    if best_cam in norm_refs and best_corr >= 0.58 and direct_margin >= 0.02 and margin >= 0.08:
        return (
            best_musical,
            best_cam,
            "HIGH",
            f"local acoustic key corroborated by independent metadata (r={best_corr:.2f}, margin={margin:.2f})",
            best_corr,
            margin,
        )
    if norm_refs and best_cam not in norm_refs:
        return (
            best_musical,
            best_cam,
            "LOW",
            f"conflicts with independent reference key ({','.join(sorted(norm_refs))}); retained in acoustic_analyses for review",
            best_corr,
            margin,
        )
    if best_corr >= 0.65 and direct_margin >= 0.025 and margin >= 0.12 and windows_agree:
        return (
            best_musical,
            best_cam,
            "LOW",
            f"standalone uncorroborated acoustic key retained in acoustic_analyses awaiting corroboration (r={best_corr:.2f}, margin={margin:.2f})",
            best_corr,
            margin,
        )
    return (
        best_musical,
        best_cam,
        "LOW",
        f"provisional acoustic key below standalone certainty gate (r={best_corr:.2f}, margin={margin:.2f}, win_agree={windows_agree})",
        best_corr,
        margin,
    )


# ---------------------------------------------------------------------------
# Public Entry Points: Analyze PCM Windows, Local File, or Bounded Drive Stream
# ---------------------------------------------------------------------------

def analyze_pcm_windows(
    windows: List[array.array],
    *,
    file_id: str = "",
    content_version: str = "",
    decode_method: str = "pcm",
    bytes_transferred: int = 0,
    parent_genre: str = "",
    subgenre: str = "",
    corroborating_bpms: Optional[Sequence[float]] = None,
    corroborating_keys: Optional[Sequence[str]] = None,
    started_mono: Optional[float] = None,
) -> AcousticAnalysisResult:
    """Run acoustic BPM + Camelot key DSP over 1 or more mono 11025 Hz float windows."""
    t0 = started_mono if started_mono is not None else time.monotonic()
    total_samples = sum(len(w) for w in windows)
    secs = total_samples / float(TARGET_SR)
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
        )

    combined_bpm_scores: Dict[float, float] = {}
    win_peaks: List[float] = []
    win_proms: List[float] = []
    win_chromas: List[List[float]] = []

    for w in windows:
        env, env_sr = _compute_onset_envelope(w)
        sc_map, w_peak, w_prom = _estimate_window_bpm_scores(env, env_sr)
        if sc_map:
            win_peaks.append(w_peak)
            win_proms.append(w_prom)
            for b_val, sc in sc_map.items():
                combined_bpm_scores[b_val] = combined_bpm_scores.get(b_val, 0.0) + sc / len(windows)
        wc = _window_harmonic_chroma(w)
        if wc is not None:
            win_chromas.append(wc)

    raw_b, final_b, oct_corr, b_conf, b_rsn, b_prom, b_spread = _resolve_tempo_and_octave(
        combined_bpm_scores,
        win_peaks,
        win_proms,
        parent_genre=parent_genre,
        subgenre=subgenre,
        corroborating_bpms=corroborating_bpms,
    )
    raw_k, cam_k, k_conf, k_rsn, k_corr, k_margin = _score_chroma_to_camelot(
        win_chromas,
        corroborating_keys=corroborating_keys,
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
) -> AcousticAnalysisResult:
    """Analyze a local WAV/FLAC/MP3/M4A/AIFF file."""
    t0 = time.monotonic()
    fid = file_id or file_path.name
    try:
        with file_path.open("rb") as fh:
            wav_res = extract_wav_windows_from_stream(fh)
        if wav_res is not None:
            windows, method = wav_res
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
) -> AcousticAnalysisResult:
    """
    Analyze a Google Drive audio track via bounded HTTP 206 Range reads (zero full-file downloads!).
    - Uses 512 KiB / 1 MiB Range blocks (~6-12 HTTP 206 requests/track instead of 120+ tiny blocks).
    - For RIFF WAVE: seeks directly to 30% and 60% PCM offsets (~5-8 MiB total, adapting to 24-bit 48/96 kHz).
    - For FLAC/MP3/M4A/AIFF/OGG: reads up to `max_file_bytes` prefix via Range and decodes via ffmpeg.
    """
    from ..services.range_reader import PerFileRangeCapError

    t0 = time.monotonic()
    ver = track.metadata.version or track.md5 or track.modified_time or ""
    before_used = int(getattr(budget, "bytes_used", 0))
    ext = Path(track.name or "").suffix.lower().lstrip(".")
    ranged_block_size = 524288 if ext == "wav" else 1048576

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

    try:
        if ext == "wav":
            # Reserve 3 ranged blocks of alignment headroom so WAV window reads never trip PerFileRangeCapError
            pcm_cap = max(1048576, max_file_bytes - 3 * ranged_block_size)
            wav_res = extract_wav_windows_from_stream(stream, max_pcm_bytes=pcm_cap)
            if wav_res is not None:
                windows, method = wav_res
                spent = int(getattr(budget, "bytes_used", 0)) - before_used
                return analyze_pcm_windows(
                    windows,
                    file_id=track.file_id,
                    content_version=ver,
                    decode_method=method,
                    bytes_transferred=spent,
                    parent_genre=parent_genre,
                    subgenre=subgenre,
                    corroborating_bpms=corroborating_bpms,
                    corroborating_keys=corroborating_keys,
                    started_mono=t0,
                )

        # Compressed container: stream bounded prefix (leaving 1 block of alignment headroom)
        stream.seek(0, io.SEEK_SET)
        cap = max(262144, max_file_bytes - ranged_block_size)
        if track.size and track.size > 0:
            cap = min(cap, int(track.size))
        prefix_bytes = stream.read(cap)
    except PerFileRangeCapError as exc:
        spent = int(getattr(budget, "bytes_used", 0)) - before_used
        return AcousticAnalysisResult(
            file_id=track.file_id,
            content_version=ver,
            status="range_cap_exceeded",
            bytes_transferred=spent,
            analysis_ms=(time.monotonic() - t0) * 1000.0,
            error_text=str(exc),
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
            analysis_ms=(time.monotonic() - t0) * 1000.0,
            decode_method=method,
            error_text=f"Unable to decode bounded ranged stream ({method})",
        )
    return analyze_pcm_windows(
        windows,
        file_id=track.file_id,
        content_version=ver,
        decode_method=method,
        bytes_transferred=spent,
        parent_genre=parent_genre,
        subgenre=subgenre,
        corroborating_bpms=corroborating_bpms,
        corroborating_keys=corroborating_keys,
        started_mono=t0,
    )
