"""Adapter from stored HDRR records into the v2.2.5 specialist authority (RC2).

The v2.2.5 candidate evaluated HDRR suggestions from a file or from fixtures. This module reads the
HDRR evidence the database already holds -- ``hdrr_tracks``, ``hdrr_artists`` and
``hdrr_artist_tracks`` -- and turns it into suggestions for :mod:`musicvault.core.hdrr_authority`.

Rules:

1. Exact recording identity wins. An ISRC match is recording-specific HIGH evidence. An exact
   normalised artist + title + version match is recording-specific MEDIUM evidence.
2. An artist-only match is an artist-derived MEDIUM hint. It is labelled as such and can never be
   persisted as accepted metadata for a specific recording.
3. A stored row older than the freshness window is labelled ``stale``. It is still evidence, but the
   caller can see that it is old.
4. No network call is made. Reusable evidence is reused, which is the whole point of the adapter.
5. Nothing is invented: a missing HDRR row is reported as ``no_hdrr_evidence``, not as a suggestion.

The module reads the database and returns data. It writes nothing.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .catalogue_authority import normalize_text, version_signature, versions_match
from .genre import canonical_subgenre

HDRR_STORE_VERSION = "v2.2.5_rc2_hdrr_store"

BASIS_RECORDING = "recording_specific"
BASIS_ARTIST = "artist_derived"

FRESHNESS_DAYS = 30

STATUS_FRESH = "fresh"
STATUS_STALE = "stale"
STATUS_UNKNOWN_AGE = "unknown_age"

MATCH_ISRC = "isrc_exact"
MATCH_ARTIST_TITLE = "artist_title_exact"
MATCH_ARTIST_ONLY = "artist_only"
MATCH_NONE = "no_hdrr_evidence"


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _json_list(value: Any) -> List[str]:
    if isinstance(value, (list, tuple)):
        return [_text(item) for item in value if _text(item)]
    try:
        loaded = json.loads(str(value or "[]"))
    except (TypeError, ValueError):
        return []
    return [_text(item) for item in loaded if _text(item)] if isinstance(loaded, list) else []


def _parse_utc(value: Any) -> Optional[datetime]:
    text = _text(value)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _freshness(updated_utc: Any, now: datetime, ttl_days: int) -> str:
    parsed = _parse_utc(updated_utc)
    if parsed is None:
        return STATUS_UNKNOWN_AGE
    return STATUS_FRESH if (now - parsed) <= timedelta(days=int(ttl_days)) else STATUS_STALE


def _artist_names(row: Mapping[str, Any]) -> List[str]:
    names = _json_list(row.get("artists_json"))
    return [name for name in names if name]


def _index_rows(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Build ISRC, artist+title and base-title indexes over stored HDRR tracks."""
    by_isrc: Dict[str, List[Mapping[str, Any]]] = {}
    by_artist_title: Dict[Tuple[str, str], List[Mapping[str, Any]]] = {}
    by_artist: Dict[str, List[Mapping[str, Any]]] = {}
    for row in rows:
        isrc = _text(row.get("isrc")).upper()
        if isrc:
            by_isrc.setdefault(isrc, []).append(row)
        title = _text(row.get("title")) or _text(row.get("norm_title"))
        signature = version_signature(title)
        for artist in _artist_names(row):
            artist_norm = normalize_text(artist)
            if not artist_norm:
                continue
            by_artist.setdefault(artist_norm, []).append(row)
            if signature["base"]:
                by_artist_title.setdefault((artist_norm, signature["base"]), []).append(row)
    return {"isrc": by_isrc, "artist_title": by_artist_title, "artist": by_artist}


def _best_row(
    candidates: Sequence[Mapping[str, Any]], title: str
) -> Optional[Mapping[str, Any]]:
    """Prefer the row whose version signature matches the library title exactly."""
    if not candidates:
        return None
    for row in candidates:
        if versions_match(_text(row.get("title")), title):
            return row
    return candidates[0]


def _subgenre_of(row: Mapping[str, Any]) -> str:
    label = _text(row.get("raw_genre_label")) or _text(row.get("raw_genre_slug"))
    return canonical_subgenre(label) or ""


def load_hdrr_suggestions(
    db: Any,
    *,
    file_ids: Optional[Iterable[str]] = None,
    now: Optional[datetime] = None,
    ttl_days: int = FRESHNESS_DAYS,
    limit: int = 0,
) -> Dict[str, Any]:
    """Read stored HDRR evidence and build suggestions for the library tracks.

    Returns ``{"suggestions": [...], "counts": {...}, "diagnostics": {...}}``. Every suggestion
    carries its basis, match kind, freshness and source row, so a caller can audit it.
    """
    now_dt = now or datetime.now(timezone.utc)
    allow = {str(item) for item in (file_ids or []) if str(item).strip()}
    tracks: List[Dict[str, Any]] = []
    hdrr_rows: List[Dict[str, Any]] = []
    artist_rows: List[Dict[str, Any]] = []
    try:
        with db._get_connection() as conn:
            sql = (
                "SELECT file_id, name, artist, title, isrc FROM tracks "
                "WHERE quarantined = 0 AND content_stale = 0"
            )
            params: Tuple[Any, ...] = ()
            if allow:
                placeholders = ",".join("?" for _ in allow)
                sql += f" AND file_id IN ({placeholders})"
                params = tuple(sorted(allow))
            sql += " ORDER BY file_id"
            if int(limit or 0) > 0:
                sql += " LIMIT ?"
                params = params + (int(limit),)
            tracks = [dict(row) for row in conn.execute(sql, params).fetchall()]
            hdrr_rows = [
                dict(row)
                for row in conn.execute(
                    "SELECT track_slug, title, norm_title, base_title, artists_json, artist_slugs_json, "
                    "raw_genre_slug, raw_genre_label, release_date, release_year, popularity, isrc, "
                    "spotify_url, detail_fetched, updated_utc FROM hdrr_tracks"
                ).fetchall()
            ]
            artist_rows = [
                dict(row)
                for row in conn.execute(
                    "SELECT artist_slug, name, norm_name, genres_json, fetched_utc, ttl_seconds "
                    "FROM hdrr_artists"
                ).fetchall()
            ]
    except Exception as exc:  # noqa: BLE001 - reported, never hidden
        return {
            "version": HDRR_STORE_VERSION,
            "status": "read_failed",
            "error": f"{type(exc).__name__}: {exc}"[:300],
            "suggestions": [],
            "counts": {},
            "diagnostics": {},
        }

    indexes = _index_rows(hdrr_rows)
    artist_index = {_text(row.get("norm_name")) or normalize_text(row.get("name")): row for row in artist_rows}
    suggestions: List[Dict[str, Any]] = []
    counts = {
        "tracks": len(tracks),
        "isrc_exact": 0,
        "artist_title_exact": 0,
        "artist_only": 0,
        "no_hdrr_evidence": 0,
        "fresh": 0,
        "stale": 0,
        "unknown_age": 0,
        "no_subgenre": 0,
    }
    for track in tracks:
        fid = _text(track.get("file_id"))
        artist = _text(track.get("artist"))
        title = _text(track.get("title"))
        isrc = _text(track.get("isrc")).upper()
        match = MATCH_NONE
        row: Optional[Mapping[str, Any]] = None
        basis = ""
        confidence = ""
        if isrc and indexes["isrc"].get(isrc):
            row = _best_row(indexes["isrc"][isrc], title)
            match, basis, confidence = MATCH_ISRC, BASIS_RECORDING, "HIGH"
        else:
            artist_norm = normalize_text(artist)
            signature = version_signature(title)
            candidates = indexes["artist_title"].get((artist_norm, signature["base"]), [])
            if candidates:
                row = _best_row(candidates, title)
                match, basis, confidence = MATCH_ARTIST_TITLE, BASIS_RECORDING, "MEDIUM"
            elif artist_norm and indexes["artist"].get(artist_norm):
                row = indexes["artist"][artist_norm][0]
                match, basis, confidence = MATCH_ARTIST_ONLY, BASIS_ARTIST, "MEDIUM"
        if row is None:
            counts["no_hdrr_evidence"] += 1
            continue
        counts[match] += 1
        subgenre = _subgenre_of(row)
        if not subgenre:
            counts["no_subgenre"] += 1
        freshness = _freshness(row.get("updated_utc"), now_dt, ttl_days)
        counts[freshness] += 1
        artist_row = artist_index.get(normalize_text(artist)) or {}
        # An artist-only hint must not carry a recording identifier: a stray row slug would be read
        # as recording-specific evidence by the specialist authority and could then be persisted.
        recording_specific = basis == BASIS_RECORDING
        suggestions.append(
            {
                "file_id": fid,
                "artist": artist,
                "title": title,
                "subgenre": subgenre,
                "confidence": confidence,
                "basis": basis,
                "match": match,
                "recording_specific": recording_specific,
                "recording_id": _text(row.get("track_slug")) if recording_specific else "",
                "isrc": _text(row.get("isrc")) if recording_specific else "",
                "source_url": _text(row.get("spotify_url")) if recording_specific else "",
                "source_label": _text(row.get("raw_genre_label")),
                "release_year": row.get("release_year"),
                "updated_utc": _text(row.get("updated_utc")),
                "freshness": freshness,
                "artist_catalogue_complete": bool(artist_row.get("catalogue_complete")),
                "self_corroborated": False,
                "independent_sources": 0,
            }
        )
    return {
        "version": HDRR_STORE_VERSION,
        "status": "ok",
        "suggestions": suggestions,
        "counts": counts,
        "diagnostics": {
            "hdrr_tracks": len(hdrr_rows),
            "hdrr_artists": len(artist_rows),
            "ttl_days": int(ttl_days),
            "network_requests": 0,
            "note": (
                "Suggestions come from stored HDRR evidence only. An artist-only match is a labelled "
                "hint, carries no recording identifier, and is never proof of a specific recording."
            ),
        },
    }


def suggestions_by_file(result: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Map file ID to its suggestion for advisory display."""
    return {
        _text(item.get("file_id")): dict(item)
        for item in result.get("suggestions") or []
        if _text(item.get("file_id"))
    }
