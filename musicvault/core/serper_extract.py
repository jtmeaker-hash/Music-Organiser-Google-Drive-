"""Deterministic, source-aware extraction for Serper/Google metadata discovery (v2.2.10).

All external text is untrusted data. This module never executes instructions from a result,
never associates a result by search rank or batch position, and never attributes metadata from
a snippet that merely mentions the requested track inside another track's result.

Field inventory (Section 2A of the v2.2.10 brief):

* Public catalogue fields (searchable): artist, title, version/remixer, bpm, key, genre
  (parent), subgenre, release_date, release_year, release_title, label, isrc,
  catalogue_number, published duration.
* Sheet-writable fields in the current repository schema: bpm, key, genre, subgenre only.
  Every other catalogue field is evidence-only and never auto-expands a Sheet column.
* Local truth (filename, Drive location, local duration, bitrate, codec, sample rate,
  loudness, acoustic measurements, user ratings, cue points) is never inferred from web data.
"""
from __future__ import annotations

import ipaddress
import re
import unicodedata
import urllib.parse
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .camelot import canonical_camelot
from .catalogue_authority import normalize_text, recording_identity
from .genre import SUBGENRE_PARENT, canonical_genre, canonical_subgenre
from .matcher import (
    extract_version_tokens,
    format_display_bpm,
    is_valid_bpm,
    normalize_key_to_camelot,
    parse_artists,
)

SERPER_EXTRACT_VERSION = "v2.2.10_serper_extract_v1"

# ---------------------------------------------------------------------------------------------
# Field inventory and groups
# ---------------------------------------------------------------------------------------------

FIELD_INVENTORY: Tuple[Dict[str, Any], ...] = (
    {
        "field": "artist",
        "label": "Artist / credits",
        "kind": "public_catalogue",
        "sheet_writable": False,
        "query_terms": (),
        "extraction": "exact matched result title/artist credit",
        "normalization": "parse_artists / normalize_text",
        "authority": "official release page or exact track database entry",
        "fallback": "existing metadata; never renamed automatically",
    },
    {
        "field": "title",
        "label": "Title",
        "kind": "public_catalogue",
        "sheet_writable": False,
        "query_terms": (),
        "extraction": "exact matched result title; base title preserved",
        "normalization": "extract_version_tokens base + normalize_text",
        "authority": "official release page or exact track database entry",
        "fallback": "existing metadata; never renamed automatically",
    },
    {
        "field": "version",
        "label": "Version / remixer / edit",
        "kind": "public_catalogue",
        "sheet_writable": False,
        "query_terms": (),
        "extraction": "remix/remixer, extended, radio, live, edit, bootleg markers",
        "normalization": "version marker comparison; exact edition match required",
        "authority": "exact recording entry with matching version",
        "fallback": "existing metadata; ambiguity holds",
    },
    {
        "field": "bpm",
        "label": "BPM",
        "kind": "public_catalogue",
        "sheet_writable": True,
        "query_terms": ("BPM",),
        "extraction": "explicit numeric tempo with BPM/tempo context",
        "normalization": "is_valid_bpm 40..350, integer round; raw preserved",
        "authority": "track-specific music databases (TuneBat/Beatport/SongBPM); existing resolver",
        "fallback": "existing catalogue providers, then optional local acoustics",
    },
    {
        "field": "key",
        "label": "Key / Camelot",
        "kind": "public_catalogue",
        "sheet_writable": True,
        "query_terms": ("key",),
        "extraction": "explicit musical key (major/minor) and/or Camelot 1A-12B",
        "normalization": "24-value Camelot; both representations cross-checked; no mode inference",
        "authority": "track-specific music databases; existing resolver",
        "fallback": "existing catalogue providers, then optional local acoustics",
    },
    {
        "field": "genre",
        "label": "Parent genre",
        "kind": "public_catalogue",
        "sheet_writable": True,
        "query_terms": ("genre",),
        "extraction": "explicit Genre/Style label on an exact recording page",
        "normalization": "existing canonical_genre taxonomy only; unknown values held",
        "authority": "recording-specific catalogue genre; HDRR preferred for hard dance subgenre",
        "fallback": "existing providers and HDRR; never inferred from artist averages",
    },
    {
        "field": "subgenre",
        "label": "Subgenre",
        "kind": "public_catalogue",
        "sheet_writable": True,
        "query_terms": ("genre",),
        "extraction": "explicit Style/Subgenre label mapped to approved taxonomy",
        "normalization": "existing canonical_subgenre; parent must match",
        "authority": "HDRR preferred for Hardstyle/Hardcore/Happy Hardcore; Serper is optional",
        "fallback": "HDRR and existing providers; missing subgenre never blocks parent routing",
    },
    {
        "field": "release_date",
        "label": "Release date / year",
        "kind": "public_catalogue",
        "sheet_writable": False,
        "query_terms": ("release date",),
        "extraction": "explicit Release Date/Released label; date precision preserved",
        "normalization": "ISO date + precision (day/month/year); original vs reissue tagged",
        "authority": "official release pages and release databases",
        "fallback": "existing candidates; evidence-only (no Sheet column)",
    },
    {
        "field": "release_year",
        "label": "Release year",
        "kind": "public_catalogue",
        "sheet_writable": False,
        "query_terms": ("release date",),
        "extraction": "year from explicit release date",
        "normalization": "4-digit year 1900..current+1",
        "authority": "official release pages and release databases",
        "fallback": "existing candidates; evidence-only",
    },
    {
        "field": "release_title",
        "label": "Album / single / release title",
        "kind": "public_catalogue",
        "sheet_writable": False,
        "query_terms": ("release",),
        "extraction": "explicit Album/Single/EP/Release title; playlist/compilation held",
        "normalization": "text trim; release type classified",
        "authority": "official release page or release database",
        "fallback": "existing candidates; evidence-only",
    },
    {
        "field": "label",
        "label": "Record label / imprint",
        "kind": "public_catalogue",
        "sheet_writable": False,
        "query_terms": ("label",),
        "extraction": "explicit Label field; uploader/distributor never treated as label",
        "normalization": "trim; imprint vs distributor classified",
        "authority": "official release page or release database",
        "fallback": "existing candidates; evidence-only",
    },
    {
        "field": "isrc",
        "label": "ISRC",
        "kind": "public_catalogue",
        "sheet_writable": False,
        "query_terms": ("ISRC",),
        "extraction": "explicit 12-character ISRC; format validated",
        "normalization": "upper-case; local ISRC conflict holds",
        "authority": "exact recording catalogue entry; official release page",
        "fallback": "existing candidates; evidence-only",
    },
    {
        "field": "catalogue_number",
        "label": "Catalogue number",
        "kind": "public_catalogue",
        "sheet_writable": False,
        "query_terms": ("catalogue number",),
        "extraction": "explicit Cat#/Catalogue Number label; never from URL ID",
        "normalization": "trim; preserve raw",
        "authority": "official release page or release database",
        "fallback": "existing candidates; evidence-only",
    },
    {
        "field": "duration",
        "label": "Published duration",
        "kind": "public_catalogue",
        "sheet_writable": False,
        "query_terms": ("duration",),
        "extraction": "explicit Duration/Length label; local duration remains authoritative",
        "normalization": "mm:ss or seconds to numeric seconds; compared with local duration",
        "authority": "release database; local file measurement wins",
        "fallback": "local measured duration; evidence-only",
    },
)

FIELD_NAMES: Tuple[str, ...] = tuple(item["field"] for item in FIELD_INVENTORY)
FIELD_INVENTORY_BY_NAME: Dict[str, Dict[str, Any]] = {item["field"]: dict(item) for item in FIELD_INVENTORY}
SHEET_WRITABLE_FIELDS: Tuple[str, ...] = tuple(
    item["field"] for item in FIELD_INVENTORY if item.get("sheet_writable")
)

FIELD_GROUPS: Dict[str, Tuple[str, ...]] = {
    "all": FIELD_NAMES,
    "bpm_key": ("bpm", "key"),
    "bpm": ("bpm",),
    "key": ("key",),
    "genre": ("genre", "subgenre"),
    "release": ("release_date", "release_year", "release_title", "label", "isrc", "catalogue_number"),
    "identity": ("artist", "title", "version"),
    "label": ("label",),
    "isrc": ("isrc",),
    "duration": ("duration",),
}

# Local/operational fields explicitly out of scope for web inference.
NON_WEB_FIELDS: Tuple[str, ...] = (
    "filename", "drive_file_id", "drive_location", "parent_folder", "size_bytes", "md5",
    "bitrate", "codec", "sample_rate", "channels", "local_duration", "loudness",
    "acoustic_bpm", "acoustic_key", "user_rating", "cue_points", "playlist_position",
    "quarantined", "scan_generation", "content_stale",
)


def inventory_report() -> Dict[str, Any]:
    """Machine-readable field inventory for reports and tests."""
    return {
        "version": SERPER_EXTRACT_VERSION,
        "fields": [dict(item) for item in FIELD_INVENTORY],
        "field_groups": {name: list(fields) for name, fields in FIELD_GROUPS.items()},
        "sheet_writable_fields": list(SHEET_WRITABLE_FIELDS),
        "non_web_fields": list(NON_WEB_FIELDS),
        "note": (
            "Only bpm, key, genre and subgenre have writable Sheet columns in the current schema. "
            "All other catalogue fields are captured as evidence-only and never auto-expand columns."
        ),
    }


# ---------------------------------------------------------------------------------------------
# Identity normalisation and query planning
# ---------------------------------------------------------------------------------------------

_PROMO_TAG_RE = re.compile(
    r"(?i)\s*[\(\[]\s*(?:official\s+)?(?:music\s+)?(?:video|audio|lyric(?:s)?\s+video|visuali[sz]er|"
    r"free\s+download|free\s+dl|out\s+now|premiere|hq|hd|320\s*kbps?|128\s*kbps?|"
    r"download\s+link|full\s+version|exclusive|supported\s+by[^\)\]]*)\s*[\)\]]",
)
_PROMO_TRAIL_RE = re.compile(
    r"(?i)\s+(?:official\s+(?:music\s+)?video|official\s+audio|lyric\s+video|visuali[sz]er|"
    r"out\s+now|free\s+download|premiere|hq|hd|320\s*kbps?)\s*$"
)


def strip_download_tags(value: Any) -> str:
    """Remove download/promo tags while keeping version/remixer markers intact."""
    text = " ".join(str(value or "").replace("\u00a0", " ").split())
    if not text:
        return ""
    previous = None
    while previous != text:
        previous = text
        text = _PROMO_TAG_RE.sub("", text).strip()
        text = _PROMO_TRAIL_RE.sub("", text).strip()
    return text


_DASH_SEPARATOR_RE = re.compile(r"\s*[\u2010-\u2015\u2212]\s*")


def _compact(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", normalize_text(value))


def _normalise_title_separators(value: Any) -> str:
    text = _DASH_SEPARATOR_RE.sub(" - ", str(value or ""))
    return " ".join(text.replace("\u00a0", " ").split())


def _split_artist_display(value: Any) -> List[str]:
    raw = strip_download_tags(value)
    if not raw:
        return []
    parts = re.split(
        r"\s*(?:,|;|/|\s&\s|\band\b|\bfeat\.?\b|\bft\.?\b|\bfeaturing\b|\bvs\.?\b|\bx\b|\bwith\b)\s*",
        raw,
        flags=re.I,
    )
    return [part.strip() for part in parts if normalize_text(part)]


def _clean_query_title(title: Any) -> str:
    """Build the title/edition part of a clean search query without artist credit clutter."""
    text = strip_download_tags(title)
    text = _normalise_title_separators(text)
    # Drop featured-credit clauses from the query only; the canonical library title is untouched.
    text = re.sub(r"(?i)\s*[\(\[]?\s*(?:feat\.?|ft\.?|featuring)\s+[^\)\]\-–—]+[\)\]]?", " ", text)
    text = re.sub(r"[\(\)\[\]]", " ", text)
    text = re.sub(r"\s+-\s+", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" -–—,;")
    return text


def _split_title_extra_qualifiers(title: Any) -> Tuple[str, Set[str]]:
    """Separate Pro Mix / remaster qualifiers that the base matcher does not parse."""
    work = str(title or "")
    extra: Set[str] = set()
    if re.search(r"(?i)\bpro\s+(?:mix|edit|version)\b", work):
        extra.add("pro")
        work = re.sub(r"(?i)\s*[\(\[]?\s*\bpro\s+(?:mix|edit|version)\b\s*[\)\]]?", " ", work)
    if re.search(r"(?i)\bremaster(?:ed)?\b", work):
        extra.add("remaster")
        work = re.sub(r"(?i)\s*[\(\[]?\s*\bremaster(?:ed)?\b\s*[\)\]]?", " ", work)
    return work.strip(), extra


def canonical_identity(artist: Any, title: Any) -> Dict[str, Any]:
    """Normalised recording identity used for query construction and exact matching."""
    clean_artist = strip_download_tags(artist)
    clean_title = _normalise_title_separators(strip_download_tags(title))
    title_for_extract, extra_markers = _split_title_extra_qualifiers(clean_title)
    base_norm, version_tokens, remixer_norm = extract_version_tokens(title_for_extract)
    version_tokens = set(version_tokens) | set(extra_markers)
    artist_tokens = [normalize_text(a) for a in parse_artists(clean_artist) if normalize_text(a)]
    artist_display_parts = _split_artist_display(clean_artist)
    # Keep a readable artist credit as well as the normalised tokens.
    artist_norm = normalize_text(clean_artist)
    query_title = _clean_query_title(clean_title)
    base_compact = _compact(base_norm)
    primary_display = artist_display_parts[0] if artist_display_parts else clean_artist
    return {
        "artist": clean_artist,
        "title": clean_title,
        "artist_norm": artist_norm,
        "artist_tokens": artist_tokens,
        "primary_artist_norm": artist_tokens[0] if artist_tokens else artist_norm,
        "primary_artist_display": primary_display,
        "base_norm": base_norm,
        "version_tokens": sorted(version_tokens),
        "remixer_norm": remixer_norm or "",
        "query_title": query_title,
        "query_display": " ".join(part for part in (clean_artist, clean_title) if part).strip(),
        "generic_title": bool(base_compact and len(base_compact) <= 3),
        "artist_roles": {
            "primary": artist_tokens[0] if artist_tokens else artist_norm,
            "featured": artist_tokens[1:],
            "remixer": remixer_norm or "",
        },
    }


def _version_markers(text: str) -> Dict[str, Any]:
    """Detect explicit edition/remix markers in a primary-track title only."""
    cleaned = _normalise_title_separators(text)
    low = " " + normalize_text(cleaned) + " "
    found: Set[str] = set()
    remixer = ""
    # Remixer is parsed only from a bounded qualifier segment or trailing dash segment, so
    # credit/SEO text after a full title cannot become part of the remixer.
    segments: List[str] = [m.group(1).strip() for m in re.finditer(r"[\(\[]([^\)\]]+)[\)\]]", cleaned)]
    dash_parts = [p.strip() for p in re.split(r"\s+-\s+", cleaned) if p.strip()]
    if len(dash_parts) > 1:
        segments.append(dash_parts[-1])
    for seg in segments:
        m = re.match(
            r"(?is)^\s*([A-Za-z0-9][A-Za-z0-9 .&'\-]{0,60}?)\s+(remix|rmx|bootleg|rework|flip|refix)\s*$",
            seg,
        )
        if m:
            candidate = normalize_text(m.group(1))
            if candidate and candidate not in ("original", "extended", "radio", "club", "vocal", "instrumental", "pro"):
                remixer = _compact(candidate)
                break
    for marker, aliases in {
        "remix": ("remix", "rmx"),
        "bootleg": ("bootleg",),
        "live": ("live",),
        "extended": ("extended mix", "extended cut", "extended version", "extended edit", "extended"),
        "radio": ("radio edit", "radio mix", "radio version", "radio cut"),
        "cut": ("mixed cut", "short cut", "club cut", "clean cut", "radio cut"),
        "vip": ("vip",),
        "instrumental": ("instrumental",),
        "acoustic": ("acoustic",),
        "spedup": ("sped up", "spedup"),
        "slowed": ("slowed",),
        "mashup": ("mashup",),
        "rework": ("rework", "flip", "refix"),
        "edit": (" edit", "edit ", "radio edit"),
        "pro": ("pro mix", "pro edit", "pro version"),
        "remaster": ("remaster", "remastered"),
    }.items():
        if any(alias in low for alias in aliases):
            found.add(marker)
    if " " in cleaned and re.search(r"(?i)\s-\s.+", cleaned) and re.search(r"(?i)\b(remix|edit|mix|bootleg|vip)\b", cleaned):
        if "mix" in low and not found:
            found.add("mix")
    return {"markers": found, "remixer_norm": remixer}


def _candidate_base_compact(track_text: str) -> str:
    """Strip edition qualifiers/feat clauses to compare the primary title base exactly."""
    text = _normalise_title_separators(track_text)
    base_norm, _tokens, _remixer = extract_version_tokens(text)
    work, _extra = _split_title_extra_qualifiers(text)
    # Remove trailing dash editions that extract_version_tokens already handles for standard cases.
    if work != text:
        base_norm, _tokens, _remixer = extract_version_tokens(work)
    # Drop feat clauses that remain in the base.
    base_norm = re.sub(r"(?i)\b(?:feat|ft|featuring)\b.*$", "", base_norm)
    # extract_version_tokens returns a compact alphanumeric base via norm().
    return base_norm


def version_exact_match(target_identity: Mapping[str, Any], candidate_text: str) -> Tuple[bool, str]:
    """Strict edition comparison: extended/radio/live/remix/edit/bootleg/pro/remaster must agree."""
    target_tokens = set(target_identity.get("version_tokens") or [])
    target_remixer = str(target_identity.get("remixer_norm") or "")
    target_markers = _version_markers(str(target_identity.get("title") or ""))["markers"]
    markers = _version_markers(candidate_text)
    c_markers: Set[str] = set(markers["markers"])
    c_remixer = str(markers["remixer_norm"] or "")
    candidate_compact = " " + _compact(candidate_text) + " "

    target_strict: Set[str] = set()
    target_named_edit = ""
    for tok in target_tokens:
        if tok.startswith("remix:"):
            target_strict.add("remix")
            target_remixer = target_remixer or tok.split(":", 1)[1]
        elif tok.startswith("edit:"):
            target_strict.add("edit")
            target_named_edit = tok.split(":", 1)[1]
        elif tok in ("extendedmix",):
            target_strict.add("extended")
        elif tok in ("radioedit",):
            target_strict.add("radio")
        elif tok in ("originalmix",):
            pass  # original/bare title are the same recording unless the result names another edition
        elif tok in ("remix", "vip", "bootleg", "live", "instrumental", "acoustic", "spedup", "slowed", "mashup", "pro", "remaster"):
            target_strict.add(tok)
        elif tok in ("rework", "flip", "refix"):
            target_strict.add("rework")
        elif tok in ("cut", "mixedcut", "shortcut", "clubcut", "cleancut", "radiocut"):
            target_strict.add("cut")
        elif tok in ("extendedcut",):
            target_strict.add("extended")
    for extra in ("pro", "remaster"):
        if extra in target_markers:
            target_strict.add(extra)

    ignore = {"mix"}
    c_strict = {m for m in c_markers if m not in ignore}
    if target_strict != c_strict:
        return False, "version_conflict"
    if target_remixer:
        target_compact = _compact(target_remixer)
        if not target_compact or target_compact not in candidate_compact:
            return False, "remixer_mismatch"
        if c_remixer and c_remixer != target_compact and target_compact not in c_remixer:
            return False, "remixer_mismatch"
    elif c_remixer and "remix" in c_markers:
        return False, "remixer_unexpected"
    if target_named_edit and _compact(target_named_edit) not in candidate_compact:
        return False, "named_edit_mismatch"
    return True, "version_exact"


def _clean_result_title(title: Any) -> str:
    text = " ".join(str(title or "").replace("\u00a0", " ").split())
    # Strip site suffix " - Tunebat", " | Beatport", etc.
    text = re.sub(
        r"(?i)\s*(?:[|\-–—]\s*)(?:tunebat|beatport|songbpm|getsongbpm|discogs|musicbrainz|"
        r"youtube|spotify|soundcloud|deezer|apple music)\s*$",
        "",
        text,
    ).strip()
    return text


def _domain_of(url: str) -> str:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


# Provenance is the underlying source, not Serper. A family is never invented from rank.
_SOURCE_CLASSES: Tuple[Tuple[Tuple[str, ...], str, str], ...] = (
    (("tunebat.com",), "tunebat", "track_database"),
    (("beatport.com",), "beatport", "track_database"),
    # BeatStats re-publishes Beatport track data (same dataset origin).
    (("beatstats.com",), "beatstats", "track_database"),
    (("songdata.io",), "songdata", "track_database"),
    (("songbpm.com",), "songbpm", "track_database"),
    (("getsongbpm.com", "getsongkey.com"), "getsongbpm", "track_database"),
    (("acousticbrainz.org",), "acousticbrainz", "track_database"),
    (("musicbrainz.org",), "musicbrainz", "release_database"),
    (("discogs.com",), "discogs", "release_database"),
    (("bandcamp.com",), "bandcamp", "official_release"),
    (("deezer.com",), "deezer", "streaming_database"),
    (("apple.com",), "apple_music", "streaming_database"),
    (("amazon.com", "amazon.co.uk", "amazon.de"), "amazon_music", "streaming_database"),
    (("youtube.com", "youtu.be"), "youtube", "video_context"),
    (("spotify.com",), "spotify", "streaming_database"),
)

_DOMAIN_PERMISSIONS: Dict[str, Set[str]] = {
    "track_database": {"artist", "title", "version", "bpm", "key", "genre", "subgenre", "release_date", "release_year", "release_title", "label", "isrc", "catalogue_number", "duration"},
    "release_database": {"artist", "title", "version", "genre", "subgenre", "release_date", "release_year", "release_title", "label", "isrc", "catalogue_number", "duration"},
    "official_release": {"artist", "title", "version", "release_date", "release_year", "release_title", "label", "isrc", "catalogue_number", "duration", "genre", "subgenre"},
    "streaming_database": {"artist", "title", "version", "release_date", "release_year", "release_title", "label", "isrc", "duration", "genre", "subgenre"},
    "video_context": {"artist", "title", "version"},
    "unknown": {"artist", "title", "version"},
}


def classify_source(url: Any) -> Dict[str, Any]:
    """Validate a public result URL and classify the underlying source family."""
    raw = str(url or "").strip()
    info: Dict[str, Any] = {
        "url": raw,
        "safe": False,
        "domain": "",
        "source_family": "unknown",
        "domain_class": "unknown",
        "allowed_fields": sorted(_DOMAIN_PERMISSIONS["unknown"]),
        "safe_error": "",
    }
    if not raw:
        info["safe_error"] = "empty_url"
        return info
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        info["safe_error"] = "malformed_url"
        return info
    if parsed.scheme.lower() not in ("http", "https"):
        info["safe_error"] = "disallowed_scheme"
        return info
    if parsed.username or parsed.password:
        info["safe_error"] = "userinfo_not_allowed"
        return info
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        info["safe_error"] = "missing_hostname"
        return info
    if host in ("localhost", "0.0.0.0", "::1") or host.endswith(".local") or host.endswith(".internal"):
        info["safe_error"] = "loopback_or_internal_host"
        return info
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            info["safe_error"] = "private_ip_blocked"
            return info
    except ValueError:
        pass
    if parsed.port is not None and parsed.port not in (80, 443):
        info["safe_error"] = "nonstandard_port"
        return info
    domain = host[4:] if host.startswith("www.") else host
    info["domain"] = domain
    info["safe"] = True
    for suffixes, family, klass in _SOURCE_CLASSES:
        if any(domain == s or domain.endswith("." + s) for s in suffixes):
            info["source_family"] = family
            info["domain_class"] = klass
            info["allowed_fields"] = sorted(_DOMAIN_PERMISSIONS[klass])
            return info
    # Unknown public page: identity-only evidence. Never accepted for BPM/key/release writes.
    return info


def _parse_result_page(raw_title: Any, identity: Mapping[str, Any]) -> Dict[str, Any]:
    """Split page boilerplate into primary track text and credited artist text."""
    title = _clean_result_title(raw_title)
    cleaned = _normalise_title_separators(title)
    truncated = bool(re.search(r"(?:\.\.\.|…)\s*$", cleaned))
    text = cleaned
    had_prefix = False
    prefix = re.match(
        r"(?is)^\s*(?:(?:song\s+)?(?:key\s*(?:&|and|\+)\s*bpm|bpm\s*(?:&|and|\+)\s*key)|(?:key|bpm))\s+for\s+",
        text,
    )
    if prefix:
        text = text[prefix.end():].strip()
        had_prefix = True
    credit = ""
    track_text = text
    lyrics_match = re.search(
        r"(?is)\s*[-–—]?\s*(?:song\s+and\s+lyrics|song\s+lyrics|lyrics)\s+by\s+(.+)$",
        track_text,
    )
    if lyrics_match:
        credit = lyrics_match.group(1).strip()
        track_text = track_text[:lyrics_match.start()].strip(" -–—")
    else:
        track_text = re.sub(
            r"(?is)\s*[-–—]?\s*(?:song\s+and\s+lyrics|song\s+lyrics)\s*$", "", track_text
        ).strip(" -–—")
        primary = _compact(identity.get("primary_artist_norm") or "")
        by_matches = list(re.finditer(r"(?i)\s+by\s+", track_text))
        for match in reversed(by_matches):
            left = track_text[:match.start()].strip()
            right = track_text[match.end():].strip()
            if not left or not right:
                continue
            if had_prefix or (primary and primary in _compact(right)):
                credit = right
                track_text = left
                break
    return {
        "title": cleaned,
        "track_text": track_text.strip(),
        "credit_text": credit.strip(),
        "truncated": truncated,
        "had_key_bpm_prefix": had_prefix,
    }


def parse_recording_id(url: Any, source: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Parse a validated host/path recording ID in its own provider namespace.

    Never cross-maps the same token between providers and never treats a catalogue ID as an ISRC.
    """
    info = dict(source or classify_source(url))
    if not info.get("safe"):
        return {}
    parsed = urllib.parse.urlparse(str(url or ""))
    domain = str(info.get("domain") or "")
    path = urllib.parse.unquote(parsed.path or "").strip("/")
    parts = [p for p in path.split("/") if p]
    namespace = ""
    kind = ""
    value = ""
    if domain == "open.spotify.com" and len(parts) >= 2 and parts[0].lower() == "track":
        if re.fullmatch(r"[A-Za-z0-9]{16,32}", parts[1]):
            namespace, kind, value = "spotify", "track", parts[1]
    elif domain in ("tunebat.com",) and len(parts) >= 3 and parts[0].lower() == "info":
        if re.fullmatch(r"[A-Za-z0-9]{16,32}", parts[-1]):
            namespace, kind, value = "tunebat", "track_info", parts[-1]
    elif domain in ("www.beatport.com", "beatport.com") and len(parts) >= 3 and parts[0].lower() == "track":
        if re.fullmatch(r"\d{4,12}", parts[-1]):
            namespace, kind, value = "beatport", "track", parts[-1]
    if not (namespace and kind and value):
        return {}
    return {
        "namespace": namespace,
        "kind": kind,
        "id": value,
        "namespace_scoped": f"{namespace}:{kind}:{value}",
        "id_type": "catalogue_recording_id",
        "is_isrc": False,
    }


def result_matches_identity(
    result: Mapping[str, Any], identity: Mapping[str, Any]
) -> Tuple[bool, str, Dict[str, Any]]:
    """Match the page's primary recording before any metadata extraction."""
    raw_title = str(result.get("title") or "")
    link = str(result.get("link") or "")
    page = _parse_result_page(raw_title, identity)
    title = page["title"]
    track_text = page["track_text"]
    credit_text = page["credit_text"]
    if not title or not track_text:
        return False, "empty_result_title", {"result_title": title}
    base_norm = _compact(identity.get("base_norm") or "")
    title_compact = _compact(track_text)
    candidate_base = _candidate_base_compact(track_text)
    source = classify_source(link)
    slug_compact = _compact(urllib.parse.unquote(urllib.parse.urlparse(link).path or "")) if source.get("safe") else ""
    if not base_norm:
        return False, "title_not_exact", {"result_title": title, "reason_detail": "target_base_missing"}
    if candidate_base != base_norm:
        # Only a visibly truncated search title may use the validated URL slug as a base fallback.
        if not (page["truncated"] and base_norm in slug_compact):
            return False, "title_not_exact", {"result_title": title, "candidate_base": candidate_base}
    primary = _compact(identity.get("primary_artist_norm") or "")
    artist_tokens = [_compact(tok) for tok in (identity.get("artist_tokens") or []) if _compact(tok)]
    if not primary:
        return False, "target_artist_missing", {"result_title": title}
    credit_compact = _compact(credit_text)
    artist_text = title_compact + " " + credit_compact + " " + slug_compact
    if credit_text and primary not in credit_compact and primary not in title_compact:
        return False, "artist_credit_mismatch", {"result_title": title, "credit": credit_compact}
    if primary not in artist_text:
        return False, "artist_not_exact", {"result_title": title}
    ok_ver, ver_reason = version_exact_match(identity, track_text)
    if not ok_ver:
        return False, ver_reason, {"result_title": title, "track_text": track_text}
    if len(artist_tokens) > 1 and not all(tok in artist_text for tok in artist_tokens):
        match_reason = "normalized_primary_artist_title_version_exact"
    else:
        match_reason = "normalized_artist_title_version_exact"
    return True, match_reason, {
        "result_title": title,
        "track_text": track_text,
        "credit_text": credit_text,
        "match_reason": match_reason,
    }


def _primary_snippet_text(snippet: Any, identity: Mapping[str, Any]) -> Dict[str, Any]:
    """Keep only primary-track snippet text; isolate recommendation/related-track tails."""
    raw = str(snippet or "")
    marker = re.search(
        r"(?i)\b(?:recommend(?:ed|ations?)?|related(?:\s+tracks?)?|similar(?:\s+tracks?)?|"
        r"you\s+may\s+also\s+like|people\s+also(?:\s+search|\s+listened)?|more\s+tracks?|"
        r"other\s+tracks?|playlist|albums?\s+by)\b\s*[:\-–]?",
        raw,
    )
    if not marker:
        return {"text": raw, "ownership": "primary_track", "recommendation_tail_ignored": False}
    prefix = raw[:marker.start()].strip()
    suffix = raw[marker.start():].strip()
    # A recommendation tail never supplies or corroborates target metadata.
    if not re.search(r"(?i)\b(?:bpm|tempo|camelot|key|minor|major)\b|\b\d{2,3}\s*bpm\b", prefix):
        return {"text": "", "ownership": "recommendation_only_ignored", "recommendation_tail_ignored": bool(suffix)}
    return {"text": prefix, "ownership": "primary_track_text", "recommendation_tail_ignored": bool(suffix)}


# ---------------------------------------------------------------------------------------------
# Field parsers
# ---------------------------------------------------------------------------------------------

_BPM_LABEL_RE = re.compile(r"(?i)\b(?:bpm|tempo)\s*[:=\-–]?\s*(\d{2,3}(?:\.\d+)?)\b")
_BPM_SUFFIX_RE = re.compile(r"(?i)\b(\d{2,3}(?:\.\d+)?)\s*(?:bpm|beats\s+per\s+minute)\b")
_KEY_LABEL_RE = re.compile(
    r"(?i)\b(?:musical\s+key|key|tonality)\s*[:=\-–]?\s*"
    r"([A-G](?:[#b♯♭]?))\s*(major|minor|maj|min|m)?\b"
)
_KEY_GENERAL_RE = re.compile(
    r"(?<![A-Za-z0-9])([A-G](?:[#b♯♭]?))\s+(major|minor)\b"
)
_KEY_SHORT_RE = re.compile(r"(?<![A-Za-z0-9])([A-G](?:[#b♯♭]?))(m|maj|min)\b")
_CAMELOT_LABEL_RE = re.compile(
    r"(?i)\b(?:camelot(?:\s+key)?|key)\s*[:=\-–]?\s*(0?[1-9]|1[0-2])\s*([ABab])\b"
)
_CAMELOT_CONTEXT_RE = re.compile(
    r"(?i)\bcamelot\b[^0-9]{0,16}(0?[1-9]|1[0-2])\s*([ABab])\b"
)
_ISRC_RE = re.compile(r"\b([A-Z]{2}[A-Z0-9]{3}\d{7})\b")
_LABEL_RE = re.compile(r"(?i)\b(?:record\s+label|label|imprint)\s*[:=\-–]\s*([^\n|;]{1,80})")
_DISTRIBUTOR_HINT_RE = re.compile(r"(?i)\b(?:distributed\s+by|distributor|distribution\s+by|exclusive\s+distribution)\b")
_RELEASE_DATE_RE = re.compile(
    r"(?i)\b(?:release(?:d)?(?:\s+date)?|date)\s*[:=\-–]\s*"
    r"([A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4}|\d{4}-\d{2}-\d{2}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}|\d{4})\b"
)
_RELEASE_TITLE_RE = re.compile(
    r"(?i)(?:\b(?:album|single|ep|release(?:\s+title)?)\s*[:=\-–]|\bfrom\s+the\s+(?:album|single|ep)\s+)\s*"
    r"[“\"']?([^\"”'\n|,;]{1,80})"
)
_CATALOGUE_RE = re.compile(
    r"(?i)\b(?:catalog(?:ue)?(?:\s*(?:number|no\.?|#))?|cat\s*#)\s*[:=\-–]\s*([A-Za-z0-9][A-Za-z0-9._\-/]{1,39})"
)
_DURATION_LABEL_RE = re.compile(r"(?i)\b(?:duration|length|track\s+time|time)\s*[:=\-–]?\s*(\d{1,2}:\d{2}(?::\d{2})?)\b")
_GENRE_LABEL_RE = re.compile(r"(?i)\b(?:genre|genres|style|styles|subgenre)\s*[:=\-–]\s*([^\n|;]{1,120})")


def _evidence(
    *,
    field: str,
    raw_value: Any,
    normalized_value: Any,
    result: Mapping[str, Any],
    source: Mapping[str, Any],
    query: str,
    matched_identity: Mapping[str, Any],
    match_reason: str,
    retrieved_utc: str,
    confidence: str = "MEDIUM",
    provenance: str = "web_search",
    hold_reason: str = "",
    excerpt: str = "",
    extra: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    snippet, _injected = _sanitize_excerpt(result.get("snippet"))
    excerpt_text = excerpt or snippet[:280]
    record: Dict[str, Any] = {
        "field": field,
        "raw_value": "" if raw_value is None else str(raw_value),
        "normalized_value": "" if normalized_value is None else str(normalized_value),
        "evidence_url": str(result.get("link") or ""),
        "domain": source.get("domain", ""),
        "source_family": source.get("source_family", "unknown"),
        "domain_class": source.get("domain_class", "unknown"),
        "query": query,
        "retrieved_utc": retrieved_utc,
        "parser_version": SERPER_EXTRACT_VERSION,
        "matched_identity": dict(matched_identity),
        "field_ownership": str((matched_identity or {}).get("field_ownership") or ""),
        "source_recording_id": str((matched_identity or {}).get("source_recording_id") or ""),
        "match_reason": match_reason,
        "provenance": provenance,
        "confidence": confidence if not hold_reason else "LOW",
        "hold_reason": hold_reason,
        "decision": "held" if hold_reason else "candidate",
        "excerpt": excerpt_text,
        "result_position": result.get("position"),
        "result_title": str(result.get("title") or ""),
    }
    if extra:
        record.update(dict(extra))
    return record


def _sanitize_excerpt(text: Any) -> Tuple[str, bool]:
    raw = str(text or "")
    # Untrusted search-result text: remove active markup and invisible bidi/zero-width controls.
    cleaned = re.sub(r"(?is)<(script|style)\b[^>]*>.*?</\1>", " [UNTRUSTED_HTML_REMOVED] ", raw)
    cleaned = re.sub(r"<[^>]{0,300}>", " ", cleaned)
    cleaned = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]+", "", cleaned)
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", cleaned).strip()
    injected = bool(
        re.search(
            r"(?i)(ignore\s+(all\s+)?(previous|prior)\s+instructions|system\s*:|drop\s+table|"
            r"write_sheet|move_file)",
            cleaned,
        )
    )
    if injected:
        cleaned = re.sub(r"(?i)(ignore\s+(all\s+)?(previous|prior)\s+instructions|system\s*:|drop\s+table|write_sheet|move_file)",
                         "[UNTRUSTED_TEXT_REDACTED]", cleaned)
    return cleaned[:400], injected


def parse_bpm_values(text: str) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Return explicit BPM raw values and malformed/implausible raw tokens."""
    values: List[Dict[str, Any]] = []
    invalid: List[str] = []
    for regex in (_BPM_LABEL_RE, _BPM_SUFFIX_RE):
        for m in regex.finditer(text or ""):
            raw = m.group(1)
            if not is_valid_bpm(raw):
                invalid.append(raw)
                continue
            values.append({"raw": raw, "source_pattern": "label" if regex is _BPM_LABEL_RE else "suffix"})
    return values, invalid


def normalize_bpm_candidate(
    raw: str,
    *,
    text: str = "",
    genre_parent: str = "",
) -> Dict[str, Any]:
    """Integer BPM under existing policy, with conservative half/double handling."""
    display = format_display_bpm(raw)
    if not display:
        return {"normalized": "", "raw": raw, "rationale": "invalid_bpm", "uncertain": False}
    value = int(display)
    low = f" {str(text or '').casefold()} "
    explicit_double = bool(re.search(r"half[-\s]?time|double[-\s]?time|half\s+tempo|double\s+tempo", low))
    explicit_slow = bool(re.search(r"slow\s*tempo|slowtempo|slow\s+version", low))
    parent = canonical_genre(genre_parent) or str(genre_parent or "").strip()
    hard_dance = parent in ("Hardstyle", "Hardcore", "Happy Hardcore")
    rationale = "explicit_tempo"
    uncertain = False
    normalized = value
    if explicit_double and hard_dance and 60 <= value <= 100 and 140 <= value * 2 <= 200:
        normalized = value * 2
        rationale = "explicit_half_time_double_supported"
    elif hard_dance and value < 140 and not explicit_slow:
        # Distinguish uncertain tempo from a wrong recording: keep the raw value, hold for review.
        uncertain = True
        rationale = "hard_dance_low_tempo_requires_support"
    return {
        "normalized": str(normalized),
        "raw": raw,
        "rationale": rationale,
        "uncertain": uncertain,
    }


def parse_musical_keys(text: str) -> List[Dict[str, str]]:
    """Extract explicit musical keys with a mode present (never infer mode)."""
    found: List[Dict[str, str]] = []
    seen: Set[Tuple[str, str]] = set()
    for regex in (_KEY_LABEL_RE, _KEY_GENERAL_RE, _KEY_SHORT_RE):
        for m in regex.finditer(text or ""):
            note = m.group(1).replace("♯", "#").replace("♭", "b")
            mode = (m.group(2) if m.lastindex and m.lastindex >= 2 else "") or ""
            mode_low = mode.casefold()
            if not mode_low:
                # Bare "Key: C" is ambiguous (no mode) and is never inferred.
                continue
            if mode_low in ("maj",):
                mode_low = "major"
            elif mode_low in ("min", "m"):
                mode_low = "minor"
            if mode_low not in ("major", "minor"):
                continue
            phrase = f"{note} {mode_low}"
            camelot = canonical_camelot(phrase)
            if not camelot:
                continue
            key = (note.upper(), mode_low)
            if key in seen:
                continue
            seen.add(key)
            found.append({"raw": m.group(0).strip(), "musical": phrase, "camelot": camelot})
    return found


def parse_camelot_keys(text: str) -> List[Dict[str, str]]:
    """Extract labelled Camelot keys (and Camelot tokens in key context)."""
    found: List[Dict[str, str]] = []
    seen: Set[str] = set()
    for regex in (_CAMELOT_LABEL_RE, _CAMELOT_CONTEXT_RE):
        for m in regex.finditer(text or ""):
            token = f"{int(m.group(1))}{m.group(2).upper()}"
            camelot = canonical_camelot(token)
            if not camelot:
                continue
            if camelot in seen:
                continue
            seen.add(camelot)
            found.append({"raw": m.group(0).strip(), "camelot": camelot})
    return found


def parse_key_field(text: str) -> Dict[str, Any]:
    """Return normalized key or conflict details from both musical and Camelot forms."""
    musical = parse_musical_keys(text)
    camelot = parse_camelot_keys(text)
    musical_values = {m["camelot"] for m in musical}
    camelot_values = {c["camelot"] for c in camelot}
    all_values = musical_values | camelot_values
    if not all_values:
        return {"normalized": "", "raw": "", "conflict": False, "cross_checked": False, "reasons": []}
    if len(all_values) > 1:
        return {
            "normalized": "",
            "raw": "; ".join(sorted({m["raw"] for m in musical} | {c["raw"] for c in camelot})),
            "conflict": True,
            "cross_checked": bool(musical and camelot),
            "reasons": [f"multiple_or_mismatched_keys:{sorted(all_values)}"],
            "musical": musical,
            "camelot": camelot,
        }
    value = next(iter(all_values))
    cross_checked = bool(musical_values and camelot_values)
    raw_parts = [m["raw"] for m in musical] + [c["raw"] for c in camelot]
    return {
        "normalized": value,
        "raw": "; ".join(dict.fromkeys(raw_parts)),
        "conflict": False,
        "cross_checked": cross_checked,
        "reasons": [],
        "musical": musical,
        "camelot": camelot,
    }


def parse_duration_seconds(text: str) -> List[Dict[str, Any]]:
    values: List[Dict[str, Any]] = []
    for m in _DURATION_LABEL_RE.finditer(text or ""):
        raw = m.group(1)
        parts = [int(p) for p in raw.split(":")]
        if len(parts) == 2:
            seconds = parts[0] * 60 + parts[1]
        elif len(parts) == 3:
            seconds = parts[0] * 3600 + parts[1] * 60 + parts[2]
        else:
            continue
        if 20 <= seconds <= 7200:
            values.append({"raw": raw, "seconds": float(seconds)})
    return values


def parse_isrc_values(text: str) -> List[str]:
    return [m.group(1).upper() for m in _ISRC_RE.finditer(text or "")]


def validate_isrc_format(value: str) -> bool:
    # 2 country letters + 3 alphanumeric registrant + 7 digits (ISO 3901 shape).
    return bool(re.fullmatch(r"[A-Z]{2}[A-Z0-9]{3}\d{7}", str(value or "").strip().upper()))


def parse_release_date(text: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for m in _RELEASE_DATE_RE.finditer(text or ""):
        raw = m.group(1).strip()
        normalized = ""
        precision = ""
        for fmt in ("%Y-%m-%d", "%B %d, %Y", "%b %d, %Y", "%B %d %Y", "%b %d %Y", "%d %B %Y", "%d %b %Y"):
            try:
                dt = datetime.strptime(raw.replace(",", ""), fmt.replace(",", ""))
                normalized = dt.strftime("%Y-%m-%d")
                precision = "day"
                break
            except ValueError:
                continue
        if not normalized and re.fullmatch(r"\d{4}", raw):
            year = int(raw)
            if 1900 <= year <= datetime.now(timezone.utc).year + 1:
                normalized = f"{year:04d}"
                precision = "year"
        if not normalized:
            continue
        context = "original"
        low = f" {text.casefold()} "
        if re.search(r"\breissue(?:d)?\b|\bre-?release\b", low):
            context = "reissue"
        elif re.search(r"\bcompilation\b|\bcompiled\b", low):
            context = "compilation"
        elif re.search(r"\balbum\b", low):
            context = "album"
        elif re.search(r"\bsingle\b|\bep\b", low):
            context = "single"
        out.append({"raw": raw, "normalized": normalized, "precision": precision, "context": context})
    return out


def parse_release_title(text: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for m in _RELEASE_TITLE_RE.finditer(text or ""):
        raw = m.group(1).strip().strip("\"'“”")
        if not raw:
            continue
        low = f" {text.casefold()} "
        if re.search(r"\bplaylist\b|\bcompilation\b|\bmix\s+by\b", low):
            out.append({"raw": raw, "normalized": raw, "hold_reason": "playlist_or_compilation_not_release_title"})
            continue
        rtype = "release"
        if re.search(r"\bsingle\b", low):
            rtype = "single"
        elif re.search(r"\balbum\b", low):
            rtype = "album"
        elif re.search(r"\bep\b", low):
            rtype = "ep"
        out.append({"raw": raw, "normalized": raw, "release_type": rtype})
    return out


def parse_label(text: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for m in _LABEL_RE.finditer(text or ""):
        value = m.group(1).strip()
        if not value:
            continue
        if _DISTRIBUTOR_HINT_RE.search(m.group(0) + " " + value):
            out.append({"raw": value, "normalized": value, "hold_reason": "distributor_not_label"})
            continue
        # Stop at common trailing words.
        value = re.split(r"(?i)\s+(?:genre|style|release|bpm|key|catalog|cat#)\b", value)[0].strip(" -–|,")
        if value:
            out.append({"raw": value, "normalized": value})
    return out


def parse_catalogue_number(text: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for m in _CATALOGUE_RE.finditer(text or ""):
        value = m.group(1).strip(" .,;")
        if value and not re.fullmatch(r"(?i)(?:music|records?|label|http|https)", value):
            out.append({"raw": value, "normalized": value})
    return out


def parse_genre_labels(text: str) -> Tuple[List[str], List[str], List[str]]:
    """Return (raw_tokens, canonical_parents, canonical_subgenres) from explicit labels only."""
    raw_tokens: List[str] = []
    parents: List[str] = []
    subs: List[str] = []
    for m in _GENRE_LABEL_RE.finditer(text or ""):
        raw = m.group(1).strip()
        parts = re.split(r"\s*[,/|]\s*|\s+-\s+", raw)
        for part in parts:
            token = part.strip(" .;")
            if not token:
                continue
            raw_tokens.append(token)
            parent = canonical_genre(token)
            sub = canonical_subgenre(token)
            if parent:
                parents.append(parent)
            if sub:
                subs.append(sub)
    return list(dict.fromkeys(raw_tokens)), list(dict.fromkeys(parents)), list(dict.fromkeys(subs))


def _local_duration_corroborated(local_duration: Any, published_seconds: float) -> Optional[bool]:
    try:
        local = float(local_duration)
    except (TypeError, ValueError):
        return None
    if local <= 0:
        return None
    return abs(local - published_seconds) <= max(3.0, local * 0.02)


def extract_from_response(
    response: Mapping[str, Any],
    *,
    identity: Mapping[str, Any],
    local_meta: Optional[Mapping[str, Any]] = None,
    query: str = "",
    retrieved_utc: Optional[str] = None,
) -> Dict[str, Any]:
    """Extract all safely attributable catalogue fields from one validated Serper response."""
    now = retrieved_utc or datetime.now(timezone.utc).isoformat()
    local_meta = dict(local_meta or {})
    organic = response.get("organic") if isinstance(response, Mapping) else None
    out: Dict[str, Any] = {
        "query": query,
        "retrieved_utc": now,
        "accepted_results": [],
        "rejected_results": [],
        "ownership_holds": [],
        "fields": {name: [] for name in FIELD_NAMES},
        "conflicts": {},
        "evidence": [],
        "results_considered": 0,
        "diagnostics": {
            "results_considered": 0,
            "accepted_primary_results": 0,
            "rejected_results": 0,
            "rejection_reasons": {},
            "field_ownership": {
                "primary_track": 0,
                "primary_track_text": 0,
                "recommendation_only_ignored": 0,
                "ambiguous_hold": 0,
            },
        },
    }

    def _diag_reject(reason: str) -> None:
        out["diagnostics"]["rejected_results"] += 1
        counts = out["diagnostics"]["rejection_reasons"]
        counts[reason] = int(counts.get(reason, 0)) + 1

    if not isinstance(organic, list):
        return out
    for pos, result in enumerate(organic):
        if not isinstance(result, Mapping):
            continue
        out["results_considered"] += 1
        out["diagnostics"]["results_considered"] += 1
        link = str(result.get("link") or "")
        source = classify_source(link)
        title = str(result.get("title") or "")
        if not source.get("safe"):
            reason = f"unsafe_url:{source.get('safe_error')}"
            out["rejected_results"].append({"title": title, "link": link, "reason": reason})
            _diag_reject("unsafe_url")
            continue
        ok_identity, reason, detail = result_matches_identity(result, identity)
        if not ok_identity:
            out["rejected_results"].append({"title": title, "link": link, "reason": reason})
            _diag_reject(reason)
            continue
        snippet_info = _primary_snippet_text(result.get("snippet"), identity)
        ownership = str(snippet_info.get("ownership") or "primary_track")
        out["diagnostics"]["field_ownership"][ownership] = (
            int(out["diagnostics"]["field_ownership"].get(ownership, 0)) + 1
        )
        out["diagnostics"]["accepted_primary_results"] += 1
        if ownership == "recommendation_only_ignored":
            out["ownership_holds"].append(
                {"title": title, "link": link, "reason": "wrong_field_ownership:recommendation_or_related_not_primary"}
            )
            out["diagnostics"]["rejection_reasons"]["wrong_field_ownership"] = (
                int(out["diagnostics"]["rejection_reasons"].get("wrong_field_ownership", 0)) + 1
            )
        recording_id = parse_recording_id(link, source)
        matched_identity = {
            "artist": identity.get("artist", ""),
            "title": identity.get("title", ""),
            "base_title": identity.get("base_norm", ""),
            "version_tokens": list(identity.get("version_tokens") or []),
            "remixer": identity.get("remixer_norm", ""),
            "result_title": detail.get("result_title", title),
            "field_ownership": ownership,
            "source_recording_id": str(recording_id.get("namespace_scoped") or ""),
        }
        allowed = set(source.get("allowed_fields") or [])
        out["accepted_results"].append(
            {
                "position": result.get("position", pos + 1),
                "title": title,
                "link": link,
                "domain": source.get("domain"),
                "source_family": source.get("source_family"),
                "domain_class": source.get("domain_class"),
                "match_reason": reason,
                "field_ownership": ownership,
                "recommendation_tail_ignored": bool(snippet_info.get("recommendation_tail_ignored")),
                "recording_id": recording_id,
            }
        )
        track_text = str(detail.get("track_text") or title)
        primary_snippet = str(snippet_info.get("text") or "")
        text = track_text + "\n" + primary_snippet
        # Retain only the primary-track snippet portion; recommendation/related tails are dropped.
        result = {**dict(result), "snippet": primary_snippet}

        def add(field: str, rec: Dict[str, Any]) -> None:
            if field in allowed:
                out["fields"][field].append(rec)
                out["evidence"].append(rec)

        # Identity fields (evidence only, never a silent rename).
        add("artist", _evidence(
            field="artist", raw_value=detail.get("result_title", title), normalized_value=identity.get("artist", ""),
            result=result, source=source, query=query, matched_identity=matched_identity, match_reason=reason,
            retrieved_utc=now, extra={"note": "matched existing identity; no rename"},
        ))
        add("title", _evidence(
            field="title", raw_value=detail.get("result_title", title), normalized_value=identity.get("title", ""),
            result=result, source=source, query=query, matched_identity=matched_identity, match_reason=reason,
            retrieved_utc=now, extra={"note": "matched existing identity; no rename"},
        ))
        add("version", _evidence(
            field="version", raw_value=detail.get("result_title", title), normalized_value=";".join(identity.get("version_tokens") or []) or "original",
            result=result, source=source, query=query, matched_identity=matched_identity, match_reason=reason,
            retrieved_utc=now,
        ))

        # BPM
        bpm_values, bpm_invalid = parse_bpm_values(text)
        unique_bpms = sorted({int(format_display_bpm(v["raw"])) for v in bpm_values if format_display_bpm(v["raw"])})
        if bpm_invalid and not bpm_values:
            out["conflicts"].setdefault("bpm", []).append("malformed_or_implausible_bpm")
        if len(unique_bpms) > 1:
            out["conflicts"].setdefault("bpm", []).append(f"multiple_bpm_values_in_result:{unique_bpms}")
            for raw_v in unique_bpms:
                add("bpm", _evidence(
                    field="bpm", raw_value=raw_v, normalized_value="", result=result, source=source,
                    query=query, matched_identity=matched_identity, match_reason=reason,
                    retrieved_utc=now, hold_reason="multiple_bpm_values_in_one_result",
                ))
        elif len(unique_bpms) == 1:
            raw_record = next(v for v in bpm_values if format_display_bpm(v["raw"]) == str(unique_bpms[0]))
            normalized = normalize_bpm_candidate(
                raw_record["raw"], text=text, genre_parent=str(local_meta.get("genre") or "")
            )
            hold = ""
            if not normalized["normalized"]:
                hold = "invalid_bpm"
            elif normalized["uncertain"]:
                hold = "tempo_uncertain_half_double_review"
            add("bpm", _evidence(
                field="bpm", raw_value=raw_record["raw"], normalized_value=normalized["normalized"],
                result=result, source=source, query=query, matched_identity=matched_identity, match_reason=reason,
                retrieved_utc=now, hold_reason=hold,
                extra={"raw_bpm": raw_record["raw"], "correction_rationale": normalized["rationale"],
                       "tempo_uncertain": bool(normalized["uncertain"])},
            ))

        # Key (musical + Camelot cross-checked)
        key_result = parse_key_field(text)
        if key_result.get("conflict"):
            out["conflicts"].setdefault("key", []).append("; ".join(key_result.get("reasons") or ["key_conflict"]))
            add("key", _evidence(
                field="key", raw_value=key_result.get("raw", ""), normalized_value="",
                result=result, source=source, query=query, matched_identity=matched_identity, match_reason=reason,
                retrieved_utc=now, hold_reason="musical_camelot_conflict_or_multiple_keys",
            ))
        elif key_result.get("normalized"):
            add("key", _evidence(
                field="key", raw_value=key_result.get("raw", ""), normalized_value=key_result["normalized"],
                result=result, source=source, query=query, matched_identity=matched_identity, match_reason=reason,
                retrieved_utc=now,
                extra={"cross_checked_musical_and_camelot": bool(key_result.get("cross_checked")),
                       "musical_values": [m["musical"] for m in key_result.get("musical") or []],
                       "camelot_values": [c["camelot"] for c in key_result.get("camelot") or []]},
            ))

        # Genre / subgenre (explicit labels only)
        raw_genres, parents, subs = parse_genre_labels(text)
        if parents:
            if len(parents) > 1:
                out["conflicts"].setdefault("genre", []).append(f"multiple_parent_genres:{parents}")
                add("genre", _evidence(
                    field="genre", raw_value=", ".join(raw_genres), normalized_value="",
                    result=result, source=source, query=query, matched_identity=matched_identity,
                    match_reason=reason, retrieved_utc=now, hold_reason="multiple_parent_genres",
                ))
            else:
                add("genre", _evidence(
                    field="genre", raw_value=", ".join(raw_genres), normalized_value=parents[0],
                    result=result, source=source, query=query, matched_identity=matched_identity,
                    match_reason=reason, retrieved_utc=now,
                ))
        if subs:
            if len(subs) > 1:
                out["conflicts"].setdefault("subgenre", []).append(f"multiple_subgenres:{subs}")
            else:
                parent_for_sub = SUBGENRE_PARENT.get(subs[0], "")
                if parents and parent_for_sub and parents[0] != parent_for_sub:
                    out["conflicts"].setdefault("subgenre", []).append(
                        f"subgenre_parent_mismatch:{subs[0]}!={parents[0]}"
                    )
                else:
                    add("subgenre", _evidence(
                        field="subgenre", raw_value=", ".join(raw_genres), normalized_value=subs[0],
                        result=result, source=source, query=query, matched_identity=matched_identity,
                        match_reason=reason, retrieved_utc=now,
                        extra={"taxonomy_parent": parent_for_sub},
                    ))

        # Release date / year
        dates = parse_release_date(text)
        unique_dates = {(d["normalized"], d["context"]) for d in dates}
        if len({d["normalized"] for d in dates}) > 1:
            out["conflicts"].setdefault("release_date", []).append("multiple_release_dates")
        elif dates:
            d = dates[0]
            hold = "reissue_or_compilation_not_original_release_date" if d["context"] in ("reissue", "compilation") else ""
            add("release_date", _evidence(
                field="release_date", raw_value=d["raw"], normalized_value=d["normalized"],
                result=result, source=source, query=query, matched_identity=matched_identity,
                match_reason=reason, retrieved_utc=now, hold_reason=hold,
                extra={"precision": d["precision"], "release_context": d["context"]},
            ))
            year = d["normalized"][:4]
            if year.isdigit():
                add("release_year", _evidence(
                    field="release_year", raw_value=d["raw"], normalized_value=year,
                    result=result, source=source, query=query, matched_identity=matched_identity,
                    match_reason=reason, retrieved_utc=now,
                    hold_reason="reissue_year_not_original" if d["context"] in ("reissue", "compilation") else "",
                    extra={"precision": "year", "release_context": d["context"]},
                ))

        # Release title
        releases = parse_release_title(text)
        if releases:
            r = releases[0]
            add("release_title", _evidence(
                field="release_title", raw_value=r["raw"], normalized_value=r.get("normalized", ""),
                result=result, source=source, query=query, matched_identity=matched_identity,
                match_reason=reason, retrieved_utc=now, hold_reason=r.get("hold_reason", ""),
                extra={"release_type": r.get("release_type", "")},
            ))

        # Label
        labels = parse_label(text)
        label_values = [l["normalized"] for l in labels if not l.get("hold_reason")]
        if len(set(label_values)) > 1:
            out["conflicts"].setdefault("label", []).append("multiple_labels_in_result")
        elif labels:
            l = labels[0]
            add("label", _evidence(
                field="label", raw_value=l["raw"], normalized_value=l.get("normalized", ""),
                result=result, source=source, query=query, matched_identity=matched_identity,
                match_reason=reason, retrieved_utc=now, hold_reason=l.get("hold_reason", ""),
            ))

        # ISRC
        isrcs = parse_isrc_values(text)
        unique_isrcs = list(dict.fromkeys(isrcs))
        local_isrc = str(local_meta.get("isrc") or "").strip().upper()
        if len(unique_isrcs) > 1:
            out["conflicts"].setdefault("isrc", []).append("multiple_isrc_values_in_result")
        elif unique_isrcs:
            isrc = unique_isrcs[0]
            hold = "" if validate_isrc_format(isrc) else "invalid_isrc_format"
            if local_isrc and isrc != local_isrc:
                hold = "isrc_conflict_with_local_metadata"
                out["conflicts"].setdefault("isrc", []).append("isrc_conflict_with_local_metadata")
            add("isrc", _evidence(
                field="isrc", raw_value=isrc, normalized_value=isrc, result=result, source=source,
                query=query, matched_identity=matched_identity, match_reason=reason,
                retrieved_utc=now, hold_reason=hold,
                extra={"isrc_format_valid": validate_isrc_format(isrc),
                       "local_isrc_match": bool(local_isrc and isrc == local_isrc),
                       "identity_note": "format_validated_only_not_identity_proof"},
            ))

        # Catalogue number
        cats = parse_catalogue_number(text)
        if cats:
            cat = cats[0]
            add("catalogue_number", _evidence(
                field="catalogue_number", raw_value=cat["raw"], normalized_value=cat["normalized"],
                result=result, source=source, query=query, matched_identity=matched_identity,
                match_reason=reason, retrieved_utc=now,
            ))

        # Published duration
        durations = parse_duration_seconds(text)
        if durations:
            dur = durations[0]
            corroborated = _local_duration_corroborated(local_meta.get("duration"), dur["seconds"])
            add("duration", _evidence(
                field="duration", raw_value=dur["raw"], normalized_value=f"{dur['seconds']:.1f}",
                result=result, source=source, query=query, matched_identity=matched_identity,
                match_reason=reason, retrieved_utc=now,
                extra={"published_duration_seconds": dur["seconds"],
                       "local_duration_seconds": local_meta.get("duration"),
                       "duration_corroborated": corroborated,
                       "local_duration_authoritative": True},
            ))
    out["diagnostics"]["conflict_fields"] = sorted(out["conflicts"])
    return out


def build_query(identity: Mapping[str, Any], missing_fields: Sequence[str]) -> str:
    """Build one recording-specific natural query with compact missing field terms."""
    missing = [f for f in missing_fields if f in FIELD_INVENTORY_BY_NAME]
    terms: List[str] = []
    if "bpm" in missing and "key" in missing:
        terms.extend(["BPM", "key"])
    elif "bpm" in missing:
        terms.append("BPM")
    elif "key" in missing:
        terms.append("key")
    if any(f in missing for f in ("release_date", "release_year", "release_title", "label", "isrc", "catalogue_number")):
        for t in ("release", "label", "ISRC"):
            if (t == "release" and any(f in missing for f in ("release_date", "release_year", "release_title"))) or (
                t == "label" and "label" in missing
            ) or (t == "ISRC" and "isrc" in missing):
                terms.append(t)
        if "catalogue_number" in missing:
            terms.append("catalogue number")
    if any(f in missing for f in ("genre", "subgenre")):
        terms.append("genre")
    if "duration" in missing and not terms:
        terms.append("duration")
    return " ".join(part for part in [identity.get("query_display") or ""] + terms if part).strip()


def build_targeted_query(
    identity: Mapping[str, Any],
    missing_fields: Sequence[str],
    *,
    cleared_domains: Sequence[str] = (),
    known_recording_id: str = "",
) -> str:
    """Build the clean source-targeted query for owner-cleared sources.

    For TuneBat BPM/key pages the page already exposes the fields, so no mandatory BPM/key words
    are added. Artist/featured clutter stays out unless a very short generic title needs its
    primary artist to disambiguate.
    """
    missing = [f for f in missing_fields if f in FIELD_INVENTORY_BY_NAME]
    domains = [str(d).strip().lower() for d in (cleared_domains or ()) if str(d).strip()]
    if not domains:
        return build_query(identity, missing)
    title = str(identity.get("query_title") or "").strip() or _clean_query_title(identity.get("title"))
    base_compact = _compact(identity.get("base_norm") or "")
    primary_display = str(identity.get("primary_artist_display") or "").strip()
    if title and primary_display and base_compact:
        # Strip an artist prefix only when the same title still carries the target base.
        prefix_re = r"(?is)^\s*" + re.escape(primary_display) + r"\s*(?:[-–—:]\s*)?(.+)$"
        match = re.match(prefix_re, title)
        if match and base_compact in _compact(match.group(1)):
            title = match.group(1).strip()
    is_generic = bool(identity.get("generic_title")) or (bool(base_compact) and len(base_compact) <= 3)
    if is_generic and primary_display and _compact(primary_display) not in _compact(title):
        title = " ".join(part for part in (title, primary_display) if part).strip()
    parts: List[str] = [title]
    known_id = str(known_recording_id or "").strip()
    if known_id and re.fullmatch(r"[A-Za-z0-9:_-]{4,80}", known_id):
        parts.append(known_id)
    bpm_key_missing = any(f in ("bpm", "key") for f in missing)
    tunebat_target = "tunebat.com" in domains and bpm_key_missing
    if not tunebat_target:
        # Preserve explicit field terms only when the target page does not already expose them.
        if "bpm" in missing and "key" in missing:
            parts.extend(["BPM", "key"])
        elif "bpm" in missing:
            parts.append("BPM")
        elif "key" in missing:
            parts.append("key")
        if any(f in missing for f in ("release_date", "release_year", "release_title")):
            parts.append("release")
        if "label" in missing:
            parts.append("label")
        if "isrc" in missing:
            parts.append("ISRC")
        if "catalogue_number" in missing:
            parts.append("catalogue number")
        if any(f in missing for f in ("genre", "subgenre")):
            parts.append("genre")
        if "duration" in missing and len(parts) == 1:
            parts.append("duration")
    parts.append("site:" + domains[0])
    return " ".join(" ".join(parts).split())


def build_refinement_queries(
    identity: Mapping[str, Any],
    remaining_fields: Sequence[str],
    *,
    permitted_domains: Sequence[str] = (),
    isrc: str = "",
    feature_credits: Sequence[str] = (),
    avoid_queries: Sequence[str] = (),
    known_recording_id: str = "",
) -> List[str]:
    """Bounded targeted refinement queries for fields still missing after query one.

    One query maximum. The exact title (including its edition/remixer marker) and artist stay
    first. Optional cues are only public identity cues: verified feature credits, a format-valid
    public ISRC already present in local metadata, or a recording-specific domain restriction
    ONLY when that domain's use is permitted. No local path, file ID, duration guess or owner
    reference value ever enters a query.
    """
    remaining = [f for f in remaining_fields if f in FIELD_INVENTORY_BY_NAME]
    out: List[str] = []
    if not remaining:
        return out
    artist = str(identity.get("artist", "") or "").strip()
    title = str(identity.get("title", "") or "").strip()
    credits = [str(c).strip() for c in (feature_credits or ()) if str(c).strip() and str(c).strip() != artist]
    cue_parts = list(dict.fromkeys(credits))
    if isrc and re.fullmatch(r"[A-Z]{2}[A-Z0-9]{3}\d{7}", str(isrc).strip().upper()):
        cue_parts.append(str(isrc).strip().upper())
    # Exact edition marker is already inside the quoted title; keep it there, never dropped.
    if "bpm" in remaining or "key" in remaining:
        missing_terms = " ".join([t for t in (("BPM" if "bpm" in remaining else ""), ("key" if "key" in remaining else "")) if t])
        text = f'"{title}" {artist} {missing_terms}'
    elif any(f in remaining for f in ("release_date", "release_year", "release_title", "label", "isrc", "catalogue_number")):
        text = f'"{title}" {artist} release label ISRC'
    elif "genre" in remaining or "subgenre" in remaining:
        text = f'"{title}" {artist} genre'
    else:
        text = f'"{title}" {artist}'
    if cue_parts:
        text = text + " " + " ".join(cue_parts)
    known_id = str(known_recording_id or "").strip()
    if known_id and re.fullmatch(r"[A-Za-z0-9:_-]{4,80}", known_id):
        text = text + " " + known_id
    domains = [str(d).strip().lower() for d in (permitted_domains or ()) if str(d).strip()]
    if domains:
        text = text + " site:" + domains[0]
    candidate = " ".join(text.split())
    avoided = {" ".join(str(q or "").split()).casefold() for q in (avoid_queries or ()) if str(q or "").strip()}
    if candidate.casefold() in avoided:
        # Never send a near-duplicate refinement of the first-pass query.
        return []
    out.append(candidate)
    # Never more than one refinement query per track; the caller takes the first only.
    return out[:1]


def minimize_evidence_for_transient(extraction: Dict[str, Any]) -> Dict[str, Any]:
    """Fail-closed minimization: remove raw snippets/titles when retention is not permitted.

    Keeps permitted minimal facts, status and provenance (field, normalized/raw numeric value,
    source family, evidence URL, query, confidence, hold reason). Excerpt/snippet text and result
    titles are removed from every evidence record in place.
    """
    seen: Set[int] = set()
    records: List[Any] = list(extraction.get("evidence") or [])
    for field_records in (extraction.get("fields") or {}).values():
        if isinstance(field_records, list):
            records.extend(field_records)
    for rec in records:
        if not isinstance(rec, dict) or id(rec) in seen:
            continue
        seen.add(id(rec))
        rec.pop("excerpt", None)
        rec.pop("result_title", None)
        if str(rec.get("field") or "") in ("artist", "title", "version"):
            rec["raw_value"] = ""
    for rejected in extraction.get("rejected_results") or []:
        if isinstance(rejected, dict):
            rejected.pop("title", None)
    return extraction
