"""Read-only recording candidate classification for incoming tracks.

Safety contract:
- Exact MD5 identifies byte-identical files only.
- Title/artist/filename matches are unverified candidates, never confirmed duplicates.
- Version/remix differences are held for review and never merged.
- Decoded PCM hashing is an opt-in, bounded helper for explicit suspect pairs only;
  it needs a supported decoder (ffmpeg) and must never be used for bulk scanning.
- No function in this module deletes, moves, renames, quarantines, ingests or picks
  a survivor. Every result carries ``auto_action = none``.
"""
from __future__ import annotations

import hashlib
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .util import extract_version_tokens, norm, parse_artists

AUTO_ACTION_NONE = "none_no_auto_delete_move_rename_quarantine_or_survivor_selection"

ST_EXACT_MD5 = "EXACT_MD5_BYTE_DUPLICATE"
ST_EXACT_RECORDING_ID = "EXACT_RECORDING_ID_IDENTITY"
ST_EXACT_ISRC = "EXACT_ISRC_IDENTITY"
ST_HOLD_IDENTITY = "HOLD_IDENTITY_REQUIRED"
ST_HOLD_VERSION = "HOLD_VERSION_REVIEW_UNVERIFIED"
ST_HOLD_AMBIGUOUS = "HOLD_AMBIGUOUS_FILENAME_ONLY"
ST_DIFF_ARTIST = "NO_DUPLICATE_EVIDENCE_DIFFERENT_ARTIST"
ST_NO_MATCH = "NEW_NO_MATCH_OBSERVED"
ST_PCM_MATCH = "PCM_DECODED_STREAM_MATCH"
ST_PCM_NO_MATCH = "PCM_DECODED_STREAM_NO_MATCH"
ST_PCM_NOT_RUN = "PCM_NOT_RUN"


def _record(row: Mapping[str, Any], *, incoming: bool = False) -> Dict[str, Any]:
    """Normalize a file record from common DB/capture/report field names."""
    def pick(*keys: str, default: Any = "") -> Any:
        for key in keys:
            if key in row and row.get(key) not in (None, ""):
                return row.get(key)
        return default

    file_id = str(pick("file_id", "incoming_file_id", "library_file_id", "id")).strip()
    name = str(pick("name", "file_name", "incoming_name", "library_name", "filename")).strip()
    md5 = str(pick("md5", "incoming_md5", "library_md5")).strip().lower()
    raw_size = pick("size", "size_bytes", "incoming_size_bytes", "library_size_bytes", default=0)
    try:
        size = int(raw_size or 0)
    except (TypeError, ValueError):
        size = 0
    artist = str(pick("artist", "embedded_artist", "incoming_artist", "library_artist")).strip()
    title = str(pick("title", "embedded_title", "incoming_title", "library_title")).strip()
    version = str(pick("version", "embedded_version", "incoming_version", "library_version")).strip()
    if not title and name:
        stem = Path(name).stem.strip()
        title = stem
    # Normalize the version using both explicit version and title suffixes.
    base_title, title_tokens, _remixer = extract_version_tokens(title)
    if not base_title:
        base_title = norm(title)
    artists = set(parse_artists(artist)) if artist else set()
    return {
        "file_id": file_id,
        "name": name,
        "md5": md5,
        "size": size,
        "artist": artist,
        "title": title,
        "base_title": base_title,
        "title_tokens": sorted(title_tokens),
        "artists": artists,
        "version": version,
        "recording_id": str(pick("recording_id", "incoming_recording_id", "library_recording_id")).strip(),
        "isrc": str(pick("isrc", "embedded_isrc", "incoming_isrc", "library_isrc")).strip().upper(),
        "location": str(pick("location", "incoming_location", "library_location", "path")).strip(),
        "incoming": bool(incoming or "incoming_file_id" in row),
    }


def _version_signature(rec: Mapping[str, Any]) -> Tuple[str, ...]:
    tokens: Set[str] = set(rec.get("title_tokens") or [])
    version = str(rec.get("version") or "").strip().lower()
    if version and version not in ("embedded", "unknown", "filename", "sheet", "folder", "tag"):
        # Version labels are stored as compact markers such as remix:hixxy.
        for part in version.replace(",", " ").split():
            if part.startswith(("remix:", "edit:")):
                tokens.add(part)
            else:
                tok = norm(part)
                if tok:
                    tokens.add(tok)
    return tuple(sorted(tokens))


def _artist_overlap(a: Set[str], b: Set[str]) -> Optional[bool]:
    if not a or not b:
        return None
    return bool(a & b)


def _pair_base(a: Mapping[str, Any], b: Mapping[str, Any], *, status: str, confidence: str,
               reason: str, evidence: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "file_a": {k: a.get(k) for k in ("file_id", "name", "md5", "size", "artist", "title", "version", "location")},
        "file_b": {k: b.get(k) for k in ("file_id", "name", "md5", "size", "artist", "title", "version", "location")},
        "status": status,
        "confidence": confidence,
        "reason": reason,
        "evidence": dict(evidence),
        "md5_equal": bool(a.get("md5") and b.get("md5") and a.get("md5") == b.get("md5")),
        "version_a": _version_signature(a),
        "version_b": _version_signature(b),
        "auto_action": AUTO_ACTION_NONE,
        "auto_delete_permitted": False,
    }


def classify_pair(raw_a: Mapping[str, Any], raw_b: Mapping[str, Any], *, incoming: bool = False) -> Dict[str, Any]:
    """Classify one pair without mutating anything. Metadata-only differences are holds."""
    a = _record(raw_a, incoming=incoming)
    b = _record(raw_b, incoming=False)
    if a["file_id"] and a["file_id"] == b["file_id"]:
        return _pair_base(a, b, status="SAME_EXACT_ID", confidence="HIGH",
                          reason="same_exact_drive_id", evidence={"file_id": a["file_id"]})
    if a["md5"] and b["md5"] and a["md5"] == b["md5"]:
        return _pair_base(a, b, status=ST_EXACT_MD5, confidence="HIGH",
                          reason="exact_md5_byte_identity",
                          evidence={"md5": a["md5"], "size_a": a["size"], "size_b": b["size"]})
    if a["recording_id"] and b["recording_id"] and a["recording_id"] == b["recording_id"]:
        return _pair_base(a, b, status=ST_EXACT_RECORDING_ID, confidence="HIGH",
                          reason="same_exact_recording_id",
                          evidence={"recording_id": a["recording_id"]})
    if a["isrc"] and b["isrc"] and a["isrc"] == b["isrc"]:
        return _pair_base(a, b, status=ST_EXACT_ISRC, confidence="HIGH",
                          reason="same_isrc_identity",
                          evidence={"isrc": a["isrc"]})

    same_base = bool(a["base_title"] and a["base_title"] == b["base_title"])
    same_title_norm = bool(norm(a["title"]) and norm(a["title"]) == norm(b["title"]))
    artist_overlap = _artist_overlap(a["artists"], b["artists"])
    va, vb = _version_signature(a), _version_signature(b)
    version_diff = va != vb or not same_title_norm
    evidence = {
        "base_title_a": a["base_title"], "base_title_b": b["base_title"],
        "title_a": a["title"], "title_b": b["title"],
        "artist_a": a["artist"], "artist_b": b["artist"],
        "artist_overlap": artist_overlap,
        "version_a": list(va), "version_b": list(vb),
        "md5_a": a["md5"], "md5_b": b["md5"],
    }
    if same_base and artist_overlap is False:
        return _pair_base(a, b, status=ST_DIFF_ARTIST, confidence="HIGH",
                          reason="same_base_title_different_artist_not_duplicate", evidence=evidence)
    if same_base and artist_overlap is True and version_diff:
        return _pair_base(a, b, status=ST_HOLD_VERSION, confidence="LOW_UNVERIFIED",
                          reason="same_base_title_and_artist_different_version_tokens", evidence=evidence)
    if same_base and artist_overlap is True and not version_diff:
        return _pair_base(a, b, status=ST_HOLD_IDENTITY, confidence="LOW_UNVERIFIED",
                          reason="same_title_artist_metadata_different_bytes_identity_unverified", evidence=evidence)
    if same_base and artist_overlap is None:
        return _pair_base(a, b, status=ST_HOLD_AMBIGUOUS, confidence="LOW_UNVERIFIED",
                          reason="same_base_title_artist_missing_or_unmatched", evidence=evidence)
    if same_title_norm and artist_overlap is None and not version_diff:
        return _pair_base(a, b, status=ST_HOLD_AMBIGUOUS, confidence="LOW_UNVERIFIED",
                          reason="same_title_artist_missing", evidence=evidence)
    return _pair_base(a, b, status=ST_NO_MATCH, confidence="NONE_OBSERVED",
                      reason="no_observed_md5_or_metadata_match", evidence=evidence)


def classify_incoming(
    incoming: Sequence[Mapping[str, Any]],
    existing: Sequence[Mapping[str, Any]],
    *,
    max_candidate_pairs: int = 5000,
) -> Dict[str, Any]:
    """Classify an incoming batch against existing library records plus intra-batch pairs.

    Returns deterministic per-pair evidence, exact-MD5 groups, status counts, unique pair/file
    counts and explicit capability limits. Never mutates input or external state.
    """
    inc = [_record(r, incoming=True) for r in incoming]
    exs = [_record(r, incoming=False) for r in existing]
    cross_pairs: List[Dict[str, Any]] = []
    exact_md5_groups_map: Dict[str, List[str]] = {}
    for rec in inc:
        if rec["md5"]:
            exact_md5_groups_map.setdefault(rec["md5"], []).append(rec["file_id"])
    for i, a in enumerate(inc):
        for b in exs:
            pair = classify_pair(a, b, incoming=True)
            if pair["status"] != ST_NO_MATCH:
                cross_pairs.append(pair)
                if len(cross_pairs) >= max_candidate_pairs:
                    break
        if len(cross_pairs) >= max_candidate_pairs:
            break
    intra_pairs: List[Dict[str, Any]] = []
    for i in range(len(inc)):
        for j in range(i + 1, len(inc)):
            pair = classify_pair(inc[i], inc[j], incoming=True)
            # Only retain intra matches or conflicts; unrelated tracks stay "no match".
            if pair["status"] != ST_NO_MATCH:
                intra_pairs.append(pair)

    def unique_pair_key(pair: Mapping[str, Any]) -> Tuple[str, str]:
        ids = sorted([str(pair["file_a"]["file_id"]), str(pair["file_b"]["file_id"])])
        return ids[0], ids[1]

    all_pairs = cross_pairs + intra_pairs
    unique_keys = {unique_pair_key(p) for p in all_pairs}
    status_counts: Dict[str, int] = {}
    for pair in all_pairs:
        st = str(pair["status"])
        status_counts[st] = status_counts.get(st, 0) + 1
    exact_cross = [p for p in cross_pairs if p["status"] == ST_EXACT_MD5]
    exact_intra = [p for p in intra_pairs if p["status"] == ST_EXACT_MD5]
    cross_files = sorted({p["file_a"]["file_id"] for p in cross_pairs})
    hold_files = sorted({p["file_a"]["file_id"] for p in cross_pairs + intra_pairs
                         if p["status"] in (ST_HOLD_IDENTITY, ST_HOLD_VERSION, ST_HOLD_AMBIGUOUS)})
    return {
        "mode": "read_only_recording_candidate_classifier",
        "auto_action": AUTO_ACTION_NONE,
        "auto_delete_permitted": False,
        "incoming_count": len(inc),
        "existing_count": len(exs),
        "coverage": {
            "incoming_with_md5": sum(1 for r in inc if r["md5"]),
            "existing_with_md5": sum(1 for r in exs if r["md5"]),
            "exact_md5_compared": sum(1 for r in inc if r["md5"]) * max(1, sum(1 for r in exs if r["md5"])),
            "cross_pairs_classified": len(cross_pairs),
            "intra_pairs_classified": len(intra_pairs),
            "unique_pairs": len(unique_keys),
            "incoming_files_with_cross_candidate": len(cross_files),
            "incoming_files_with_unverified_hold": len(hold_files),
        },
        "status_counts": status_counts,
        "exact_md5_groups": [
            {"md5": md5, "file_ids": sorted(ids), "kind": "cross_library" if len(ids) > 1 else "single"}
            for md5, ids in sorted(exact_md5_groups_map.items())
        ],
        "exact_md5_cross_library_matches": exact_cross,
        "exact_md5_intra_batch_matches": exact_intra,
        "cross_library_candidate_pairs": cross_pairs,
        "intra_batch_candidate_pairs": intra_pairs,
        "unique_pair_count": len(unique_keys),
        "capability_limits": [
            "Exact MD5 proves byte-identical files only.",
            "Metadata/version matches are holds and never proof of duplicate identity.",
            "Decoded PCM hash is available only for explicit small local suspect pairs via analyze_pcm_pair().",
            "No deletion, trash, move, rename, quarantine, ingest index or survivor selection is performed.",
        ],
    }


def compute_decoded_pcm_sha256(
    path: Path | str,
    *,
    ffmpeg: str = "ffmpeg",
    max_bytes: int = 250_000_000,
    timeout_seconds: int = 120,
) -> Dict[str, Any]:
    """Hash decoded PCM for one local file using ffmpeg, with strict size/time bounds.

    ``max_bytes`` caps the compressed input file size, not decoded output size. The
    decoded stream is read incrementally and hashed; no temporary audio file is kept.
    """
    p = Path(path).expanduser()
    base: Dict[str, Any] = {"path": str(p), "auto_action": AUTO_ACTION_NONE, "max_bytes": int(max_bytes)}
    if not p.is_file():
        return {**base, "status": ST_PCM_NOT_RUN, "reason": "file_missing"}
    try:
        size = p.stat().st_size
    except OSError as exc:
        return {**base, "status": ST_PCM_NOT_RUN, "reason": f"stat_error:{type(exc).__name__}"}
    base["size_bytes"] = size
    if size > max_bytes:
        return {**base, "status": ST_PCM_NOT_RUN, "reason": "size_cap_exceeded"}
    exe = shutil.which(ffmpeg)
    if not exe:
        return {**base, "status": ST_PCM_NOT_RUN, "reason": "ffmpeg_not_available"}
    cmd = [
        exe, "-v", "error", "-nostdin", "-i", str(p), "-map", "0:a:0",
        "-f", "s32le", "-c:a", "pcm_s32le", "-",
    ]
    digest = hashlib.sha256()
    total = 0
    try:
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout_seconds, check=False,
        )
    except subprocess.TimeoutExpired:
        return {**base, "status": ST_PCM_NOT_RUN, "reason": "timeout_cap_exceeded"}
    except OSError as exc:
        return {**base, "status": ST_PCM_NOT_RUN, "reason": f"exec_error:{type(exc).__name__}"}
    if proc.returncode != 0:
        return {
            **base, "status": ST_PCM_NOT_RUN, "reason": "decode_failed",
            "ffmpeg_returncode": proc.returncode,
            "stderr_bytes": len(proc.stderr or b""),
        }
    data = proc.stdout or b""
    digest.update(data)
    total = len(data)
    if total == 0:
        return {**base, "status": ST_PCM_NOT_RUN, "reason": "empty_decoded_stream"}
    return {
        **base,
        "status": "PCM_HASHED",
        "pcm_sha256": digest.hexdigest(),
        "decoded_bytes": total,
        "format": "s32le",
        "decoder": "ffmpeg",
    }


def analyze_pcm_pair(
    path_a: Path | str,
    path_b: Path | str,
    *,
    ffmpeg: str = "ffmpeg",
    max_total_bytes: int = 250_000_000,
    timeout_seconds: int = 120,
) -> Dict[str, Any]:
    """Compare decoded PCM for one explicit suspect pair within a total size cap.

    A decoded stream match is strong lossless evidence for the compared streams. A
    mismatch is NOT proof that two tracks are different (lossy codecs, resampling,
    edits and mastering changes alter the decoded stream).
    """
    pa, pb = Path(path_a).expanduser(), Path(path_b).expanduser()
    base = {
        "path_a": str(pa), "path_b": str(pb),
        "auto_action": AUTO_ACTION_NONE,
        "auto_delete_permitted": False,
        "max_total_bytes": int(max_total_bytes),
        "pcm_match_is_not_title_duration_or_md5_inequality_claim": True,
    }
    if not pa.is_file() or not pb.is_file():
        return {**base, "status": ST_PCM_NOT_RUN, "reason": "file_missing"}
    try:
        total = pa.stat().st_size + pb.stat().st_size
    except OSError as exc:
        return {**base, "status": ST_PCM_NOT_RUN, "reason": f"stat_error:{type(exc).__name__}"}
    base["total_input_bytes"] = total
    if total > max_total_bytes:
        return {**base, "status": ST_PCM_NOT_RUN, "reason": "size_cap_exceeded"}
    ha = compute_decoded_pcm_sha256(pa, ffmpeg=ffmpeg, max_bytes=max_total_bytes, timeout_seconds=timeout_seconds)
    hb = compute_decoded_pcm_sha256(pb, ffmpeg=ffmpeg, max_bytes=max_total_bytes, timeout_seconds=timeout_seconds)
    out = {**base, "a": ha, "b": hb}
    if ha.get("status") != "PCM_HASHED" or hb.get("status") != "PCM_HASHED":
        reasons = sorted({str(ha.get("reason") or ha.get("status")), str(hb.get("reason") or hb.get("status"))})
        return {**out, "status": ST_PCM_NOT_RUN, "reason": ";".join(reasons)}
    match = bool(
        ha.get("pcm_sha256") == hb.get("pcm_sha256")
        and ha.get("decoded_bytes") == hb.get("decoded_bytes")
    )
    return {
        **out,
        "status": ST_PCM_MATCH if match else ST_PCM_NO_MATCH,
        "pcm_sha256_a": ha.get("pcm_sha256"),
        "pcm_sha256_b": hb.get("pcm_sha256"),
        "decoded_bytes_a": ha.get("decoded_bytes"),
        "decoded_bytes_b": hb.get("decoded_bytes"),
        "reason": "decoded_pcm_streams_identical" if match else "decoded_pcm_streams_differ_not_proof_of_nonduplicate",
    }
