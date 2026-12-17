"""Shared pure helpers for MusicVault V3.

No module in this file performs network I/O or mutates external state.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

# ---------------------------------------------------------------------------
# Time, hashing and serialization
# ---------------------------------------------------------------------------


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_iso(dt: Optional[datetime] = None) -> str:
    value = dt or utc_now()
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def sha256_text(text: Any) -> str:
    data = text if isinstance(text, bytes) else str(text).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path | str) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def stable_fingerprint(*parts: Any) -> str:
    return sha256_text("|".join(canonical_json(p) if not isinstance(p, str) else p for p in parts))


def safe_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return int(round(value))
    text = str(value).strip()
    if not text:
        return None
    try:
        num = float(text)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return int(round(num))


def safe_float(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return num


# ---------------------------------------------------------------------------
# Formula-safe text and IDs
# ---------------------------------------------------------------------------

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_FORMULA_SAFE_URL_PREFIXES = ("https://", "http://")


def formula_safe_text(value: Any) -> str:
    """Return text that cannot be interpreted as a spreadsheet formula.

    With RAW writes Google Sheets stores text literally.  The leading apostrophe also keeps
    spreadsheet imports / USER_ENTERED consumers safe.  Legitimate http(s) URLs are preserved.
    """
    if value is None:
        return ""
    text = str(value)
    if not text:
        return ""
    low = text.casefold()
    for prefix in _FORMULA_SAFE_URL_PREFIXES:
        if low.startswith(prefix):
            return text
    if text[0] in _FORMULA_PREFIXES:
        return "'" + text
    return text


ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{6,200}$")


def is_valid_drive_id(value: Any) -> bool:
    return bool(ID_PATTERN.fullmatch(str(value or "").strip()))


def safe_filename_component(value: Any, fallback: str = "item") -> str:
    text = str(value or "").strip()
    text = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", "_", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    return (text or fallback)[:180]


# ---------------------------------------------------------------------------
# Text normalization / identity matching (adapted from v2.2 matcher)
# ---------------------------------------------------------------------------

_AUDIO_EXTS = {".mp3", ".wav", ".flac", ".aiff", ".aif", ".m4a", ".ogg", ".opus", ".aac"}
_ARTIST_ALIASES = {"rebellion": "rebelion"}

_MUSICAL_NOTE_TO_PC: Dict[str, int] = {
    "c": 0, "b#": 0, "c#": 1, "db": 1, "d": 2, "d#": 3, "eb": 3, "e": 4, "fb": 4,
    "f": 5, "e#": 5, "f#": 6, "gb": 6, "g": 7, "g#": 8, "ab": 8, "a": 9, "a#": 10,
    "bb": 10, "b": 11, "cb": 11,
}

_REMIXER_SUFFIX_RE = re.compile(
    r"^\s*(?P<remixer>.+?)\s+(?P<kind>remix|bootleg|rework|flip|refix|mashup)\s*$",
    re.IGNORECASE,
)
_PAREN_QUALIFIER_RE = re.compile(r"[\(\[][^\)\]]+[\)\]]")
_QUALIFIER_SPLIT_RE = re.compile(r"[\s\-/]+")


def norm(s: Any) -> str:
    """NFKD, casefold, alphanumeric only."""
    if s is None:
        return ""
    text = str(s).replace("official decibel", "decibel")
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed.casefold() if c.isalnum())


def norm_family(value: Any) -> str:
    """Normalize provider/family identifiers without stripping internal underscores."""
    if value is None:
        return ""
    text = str(value).strip().lower()
    chars = [c if (c.isalnum() or c == "_") else "_" for c in text]
    out = "".join(chars).strip("_")
    while "__" in out:
        out = out.replace("__", "_")
    return out


def artist_alias(value: str) -> str:
    key = norm(value)
    return _ARTIST_ALIASES.get(key, key)


def parse_artists(artist_str: Any) -> List[str]:
    if not artist_str:
        return []
    tokens = re.split(
        r"\s*(?:,|;|/|\s&\s|\band\b|\bfeat\.?\b|\bft\.?\b|\bfeaturing\b|\bvs\.?\b|\bx\b|\bwith\b)\s*",
        str(artist_str),
        flags=re.I,
    )
    return [artist_alias(t) for t in tokens if norm(t)]


def extract_version_tokens(title: Any) -> Tuple[str, Set[str], str]:
    """Return (normalized_base_title, version_tokens, normalized_remixer)."""
    if not title:
        return "", set(), ""
    work = str(title)
    tokens: Set[str] = set()
    remixer_norm = ""

    def inspect(q_text: str) -> bool:
        nonlocal remixer_norm
        q_clean = q_text.strip()
        if re.match(r"^(?:feat\.?|ft\.?|featuring)\b", q_clean, flags=re.I):
            return False
        m = _REMIXER_SUFFIX_RE.match(q_clean)
        if m:
            rem_raw = m.group("remixer").strip()
            mod = re.match(r"^(?P<base>.+?)\s+(?P<mod>extended|radio|club)$", rem_raw, flags=re.I)
            if mod and norm(mod.group("base")):
                ml = mod.group("mod").casefold()
                if ml == "extended":
                    tokens.add("extendedmix")
                elif ml in ("radio", "club"):
                    tokens.add("radioedit")
                rem_raw = mod.group("base").strip()
            if norm(rem_raw) not in ("original", "extended", "radio", "club", "vocal", "instrumental"):
                remixer_norm = artist_alias(rem_raw)
                tokens.add(f"remix:{remixer_norm}")
                return True
        low = q_clean.casefold()
        matched = False
        for kw in (
            "remix", "vip", "bootleg", "rework", "flip", "radio edit", "extended mix",
            "instrumental", "live", "sped up", "slowed", "radio mix", "short cut", "radio cut",
        ):
            if kw in low:
                tokens.add(norm(kw))
                matched = True
        if re.search(r"\bextended(?:\s+(?:mix|version|cut|edit))?\b", low):
            tokens.add("extendedmix")
            matched = True
        m_edit = re.match(r"^(?P<q>.+?)\s+edit$", q_clean, flags=re.I)
        if m_edit:
            eq = artist_alias(m_edit.group("q").strip())
            if eq in ("radio", "short", "club", "clean", "vocal", "original"):
                tokens.add("radioedit")
            elif eq == "extended":
                tokens.add("extendedmix")
            elif eq:
                tokens.add(f"edit:{eq}")
            matched = True
        elif re.search(r"\b(?:radio|short|clean)\s+(?:edit|mix)\b|\b(?:club|vocal|original)\s+edit\b", low) or low == "edit":
            tokens.add("radioedit")
            matched = True
        if re.search(r"\boriginal(?:\s+(?:mix|version))?\b", low):
            tokens.add("originalmix")
            matched = True
        return matched

    def strip_if_version(match: re.Match) -> str:
        inner = match.group(0)[1:-1]
        if inspect(inner):
            return " "
        if re.match(r"^(?:feat\.?|ft\.?|featuring)\b", inner.strip(), flags=re.I):
            return " "
        return match.group(0)

    stripped = _PAREN_QUALIFIER_RE.sub(strip_if_version, work)
    if " - " in stripped:
        left, right = stripped.rsplit(" - ", 1)
        if inspect(right):
            stripped = left
    return norm(stripped), tokens, remixer_norm


def version_label_from_title(title: Any) -> str:
    """Return a meaningful edition label (``remix:hixxy`` etc.), never an origin marker."""
    _base, tokens, remixer = extract_version_tokens(title)
    out = set(tokens)
    if remixer and not any(t.startswith("remix:") for t in out):
        out.add(f"remix:{remixer}")
    return ",".join(sorted(out))


def effective_version_label(value: Any, title: Any = "") -> str:
    """Normalize legacy identity-origin markers stored in the version field."""
    raw = str(value or "").strip()
    if raw.lower() in ("", "embedded", "filename", "sheet", "folder", "tag", "local_tag", "unknown"):
        return version_label_from_title(title) if title else ""
    return raw


def versions_compatible(query_title: Any, candidate_title: Any) -> bool:
    _, q_vers, q_rem = extract_version_tokens(query_title)
    _, c_vers, c_rem = extract_version_tokens(candidate_title)
    if q_rem != c_rem:
        return False
    strict = {
        "remix", "vip", "bootleg", "rework", "flip", "instrumental", "live", "spedup",
        "slowed", "radiomix", "shortcut", "radiocut",
    }
    q_strict = {v for v in q_vers if v in strict or v.startswith(("remix:", "edit:"))}
    c_strict = {v for v in c_vers if v in strict or v.startswith(("remix:", "edit:"))}
    if q_strict != c_strict:
        return False
    if ("radioedit" in q_vers and "extendedmix" in c_vers) or ("extendedmix" in q_vers and "radioedit" in c_vers):
        return False
    if ("originalmix" in q_vers and ({"extendedmix", "radioedit"} & c_vers)) or (
        "originalmix" in c_vers and ({"extendedmix", "radioedit"} & q_vers)
    ):
        return False
    return True


def match_track(query_artist: Any, query_title: Any, candidate_title: Any, candidate_artists: Sequence[str]) -> bool:
    if not query_artist or not query_title or not candidate_title:
        return False
    if not versions_compatible(query_title, candidate_title):
        return False
    q_base, _, q_rem = extract_version_tokens(query_title)
    c_base, _, c_rem = extract_version_tokens(candidate_title)
    if norm(query_title) != norm(candidate_title):
        if not q_base or q_base != c_base:
            return False
    q_artists = set(parse_artists(query_artist))
    if q_rem:
        q_artists.add(q_rem)
    c_artists: Set[str] = set()
    for item in candidate_artists or ():
        c_artists.update(parse_artists(item))
    if c_rem:
        c_artists.add(c_rem)
    return bool(q_artists & c_artists)


# ---------------------------------------------------------------------------
# BPM and Camelot key vocabulary / conversion
# ---------------------------------------------------------------------------

CAMELOT_NUMBERS: Tuple[int, ...] = tuple(range(1, 13))
CAMELOT_KEYS: Tuple[str, ...] = tuple(f"{n}{m}" for n in CAMELOT_NUMBERS for m in ("A", "B"))


def is_valid_camelot(value: Any) -> bool:
    return bool(re.fullmatch(r"(?:[1-9]|1[0-2])[AB]", str(value or "").strip()))


def _camelot_key(pitch_class: int, mode: int) -> Optional[str]:
    if type(pitch_class) is not int or pitch_class not in range(12) or mode not in (0, 1):
        return None
    major_wheel = [8, 3, 10, 5, 12, 7, 2, 9, 4, 11, 6, 1]
    minor_wheel = [5, 12, 7, 2, 9, 4, 11, 6, 1, 8, 3, 10]
    wheel = major_wheel if mode == 1 else minor_wheel
    return f"{wheel[pitch_class]}{'B' if mode == 1 else 'A'}"


def normalize_key_to_camelot(raw_key: Any) -> str:
    """Convert Camelot, OpenKey or musical notation to canonical 1A-12B. Never guesses."""
    if raw_key is None:
        return ""
    s = str(raw_key).strip()
    if not s:
        return ""
    m = re.fullmatch(r"0?([1-9]|1[0-2])\s*([ABab])", s)
    if m:
        return f"{int(m.group(1))}{m.group(2).upper()}"
    m = re.fullmatch(r"0?([1-9]|1[0-2])\s*([mdMD])", s)
    if m:
        num = int(m.group(1))
        cam_num = ((num + 7 - 1) % 12) + 1
        return f"{cam_num}{'A' if m.group(2).lower() == 'm' else 'B'}"
    s_clean = s.replace("♯", "#").replace("♭", "b")
    s_clean = re.sub(r"(?i)\b([A-G])\s*[- ]?\s*sharp\b", r"\1#", s_clean)
    s_clean = re.sub(r"(?i)\b([A-G])\s*[- ]?\s*flat\b", r"\1b", s_clean)
    m = re.fullmatch(r"([A-Ga-g][#b]?)\s*(maj(?:or)?|min(?:or)?|m)?", s_clean, flags=re.I)
    if m:
        pc = _MUSICAL_NOTE_TO_PC.get(m.group(1).lower())
        if pc is not None:
            qual = (m.group(2) or "").lower()
            mode = 0 if qual in ("m", "min", "minor") else 1
            return _camelot_key(pc, mode) or ""
    return ""


def canonical_camelot(value: Any) -> str:
    cam = normalize_key_to_camelot(value)
    return cam if is_valid_camelot(cam) else ""


def camelot_to_musical(value: Any) -> str:
    cam = canonical_camelot(value)
    if not cam:
        return ""
    pitch_names = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
    minor_pc = {1: 8, 2: 3, 3: 10, 4: 5, 5: 0, 6: 7, 7: 2, 8: 9, 9: 4, 10: 11, 11: 6, 12: 1}
    major_pc = {1: 11, 2: 6, 3: 1, 4: 8, 5: 3, 6: 10, 7: 5, 8: 0, 9: 7, 10: 2, 11: 9, 12: 4}
    num = int(cam[:-1])
    pc = minor_pc[num] if cam.endswith("A") else major_pc[num]
    return f"{pitch_names[pc]} {'minor' if cam.endswith('A') else 'major'}"


def canonical_bpm_int(value: Any, *, allow_decimal_rounding: bool = True) -> Optional[int]:
    """Return an integer full-tempo BPM in [40, 350], or None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        text = re.sub(r"(?i)\s*bpm\s*$", "", value.strip())
        if not text:
            return None
        try:
            num = float(text)
        except ValueError:
            return None
    else:
        num = safe_float(value)
        if num is None:
            return None
    if not math.isfinite(num):
        return None
    if not allow_decimal_rounding and abs(num - round(num)) > 1e-9:
        return None
    intval = int(round(num))
    if 40 <= intval <= 350:
        return intval
    return None


def format_bpm_int(value: Any) -> str:
    intval = canonical_bpm_int(value)
    return str(intval) if intval is not None else ""


def is_valid_bpm(value: Any) -> bool:
    return canonical_bpm_int(value) is not None


# ---------------------------------------------------------------------------
# CSV / JSON helpers
# ---------------------------------------------------------------------------


def write_json(path: Path | str, payload: Any) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    tmp.replace(p)
    return p


def write_csv(path: Path | str, rows: Iterable[Dict[str, Any]], columns: Optional[Sequence[str]] = None) -> Path:
    import csv

    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    materialized = list(rows)
    cols = list(columns) if columns else sorted({k for row in materialized for k in row})
    tmp = p.with_suffix(p.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        writer.writeheader()
        for row in materialized:
            writer.writerow({c: ("=" + str(row.get(c, "")) if str(row.get(c, "")).startswith(("=", "+", "-", "@")) and not str(row.get(c, "")).startswith(("http://", "https://")) else row.get(c, "")) for c in cols})
    tmp.replace(p)
    return p


def chunked(items: Sequence[Any], size: int = 400) -> Iterable[List[Any]]:
    for start in range(0, len(items), size):
        yield list(items[start : start + size])
