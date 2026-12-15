"""Deterministic, read-only Stage D pilot selection for the Serper owner pilot (v2.2.10).

The tool never invents file IDs. It reads the owner SQLite database through existing read-only
selection helpers, excludes the three benchmark tracks (passed explicitly), removes duplicates,
and picks at most ``limit`` exact IDs across source and Vault, remixes/edits, previous failures
and multiple genres. No network call, no paid query, no Sheet/Drive/DB write happens here.
"""
from __future__ import annotations

import hashlib
import json
import pathlib
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .exports import write_export_pair
from .serper_workflow import _safe_query_check, select_serper_tracks

PILOT_SELECT_VERSION = "v2.2.10_pilot_select_v1"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _order_key(file_id: str) -> str:
    """Stable pseudo-random order so selection is deterministic and not alphabetical."""
    return hashlib.sha256(("serper_pilot:" + str(file_id)).encode("utf-8")).hexdigest()


def _identity_dedupe_key(item: Mapping[str, Any]) -> Tuple[str, str, Tuple[str, ...], str]:
    ident = item.get("identity") or {}
    return (
        str(ident.get("artist_norm") or ""),
        str(ident.get("base_norm") or ""),
        tuple(sorted(str(t) for t in (ident.get("version_tokens") or []))),
        str(ident.get("remixer_norm") or ""),
    )


def _category(item: Mapping[str, Any]) -> Dict[str, Any]:
    ident = item.get("identity") or {}
    tokens = list(ident.get("version_tokens") or [])
    remixer = str(ident.get("remixer_norm") or "")
    field_info = item.get("field_info") or {}
    genre = str((field_info.get("genre") or {}).get("existing_value") or "").strip()
    candidates = list(item.get("candidates") or [])
    if not genre:
        track = item.get("track")
        meta = getattr(track, "metadata", None)
        genre = str(getattr(meta, "embedded_genre", None) or "").strip()
    if not genre:
        for cand in candidates:
            cand_genres = getattr(cand, "genre", None)
            if isinstance(cand_genres, (list, tuple)) and cand_genres:
                genre = str(cand_genres[0] or "").strip()
                if genre:
                    break
            elif cand_genres:
                genre = str(cand_genres).strip()
                if genre:
                    break
    if not genre:
        genre = "unknown"
    previous_failure = (not candidates) or any(bool(getattr(c, "is_stale", False)) for c in candidates)
    return {
        "role": str(item.get("role") or "unknown"),
        "genre": genre,
        "edition": "remix_or_edit" if (tokens or remixer) else "standard",
        "previous_failure": bool(previous_failure),
    }


def _entry(rank: int, item: Mapping[str, Any]) -> Dict[str, Any]:
    ident = item.get("identity") or {}
    cat = _category(item)
    return {
        "rank": rank,
        "file_id": str(item.get("file_id") or ""),
        "artist": str(ident.get("artist") or ""),
        "title": str(ident.get("title") or ""),
        "role": cat["role"],
        "genre": cat["genre"],
        "edition": cat["edition"],
        "previous_failure": cat["previous_failure"],
        "requested_fields": list(item.get("requested_fields") or []),
        "query": str(item.get("query") or ""),
    }


def select_pilot_tracks(
    db: Any,
    config: Any,
    *,
    limit: int = 25,
    scope: str = "all",
    fields: str = "bpm-key",
    exclude_ids: Sequence[str] = (),
    legacy_regression_ids: Sequence[str] = (),
    extra_forbidden_tokens: Sequence[str] = (),
) -> Dict[str, Any]:
    """Deterministically select up to ``limit`` exact IDs from unresolved/held tracks (read-only)."""
    limit_int = max(1, int(limit or 25))
    exclude = {str(x).strip() for x in (exclude_ids or ()) if str(x).strip()}
    legacy_ids = [str(x).strip() for x in (legacy_regression_ids or ()) if str(x).strip()]
    exclude |= set(legacy_ids)

    selection = select_serper_tracks(
        db, config, fields=fields, scope=scope, limit=1_000_000, file_ids=None, include_disputed=False
    )
    selected_all = list(selection.get("selected") or [])
    prefilter_counts: Counter = Counter()
    eligible_roles: Counter = Counter()
    for item in selected_all:
        cat = _category(item)
        eligible_roles[cat["role"]] += 1
        prefilter_counts[cat["edition"]] += 1

    excluded_exact = 0
    duplicate_count = 0
    duplicate_examples: List[Dict[str, str]] = []
    seen_identity: Dict[Tuple[str, str, Tuple[str, ...], str], str] = {}
    candidates: List[Dict[str, Any]] = []
    for item in sorted(selected_all, key=lambda it: _order_key(str(it.get("file_id") or ""))):
        fid = str(item.get("file_id") or "")
        if not fid:
            continue
        if fid in exclude:
            excluded_exact += 1
            continue
        key = _identity_dedupe_key(item)
        if key in seen_identity:
            duplicate_count += 1
            if len(duplicate_examples) < 10:
                duplicate_examples.append({"kept_file_id": seen_identity[key], "skipped_file_id": fid})
            continue
        seen_identity[key] = fid
        candidates.append(item)

    # Buckets across role, edition/remix class and previous failure status (deterministic order).
    buckets: Dict[Tuple[str, str, bool], List[Dict[str, Any]]] = {}
    for item in candidates:
        cat = _category(item)
        buckets.setdefault((cat["role"], cat["edition"], cat["previous_failure"]), []).append(item)
    for key in buckets:
        buckets[key].sort(key=lambda it: _order_key(str(it.get("file_id") or "")))

    picked: List[Dict[str, Any]] = []
    picked_ids: set = set()
    genre_counts: Counter = Counter()
    remaining: Dict[Tuple[str, str, bool], List[Dict[str, Any]]] = {
        key: list(items) for key, items in sorted(buckets.items())
    }
    carry: List[Dict[str, Any]] = []
    # Pass 1: round-robin across buckets, preferring genres not yet in the sample.
    progress = True
    while len(picked) < limit_int and progress:
        progress = False
        for key in sorted(remaining):
            if len(picked) >= limit_int:
                break
            pool = remaining[key]
            while pool:
                item = pool.pop(0)
                genre = _category(item)["genre"]
                if genre_counts[genre] > 0:
                    carry.append(item)
                    continue
                fid = str(item.get("file_id") or "")
                if fid in picked_ids:
                    continue
                picked.append(item)
                picked_ids.add(fid)
                genre_counts[genre] += 1
                progress = True
                break
    # Pass 2: fill from the deterministic carry/remainder order.
    remainder = carry + [item for key in sorted(remaining) for item in remaining[key]]
    for item in remainder:
        if len(picked) >= limit_int:
            break
        fid = str(item.get("file_id") or "")
        if fid in picked_ids:
            continue
        picked.append(item)
        picked_ids.add(fid)
        genre_counts[_category(item)["genre"]] += 1

    entries = [_entry(i + 1, item) for i, item in enumerate(picked[:limit_int])]
    for entry in entries:
        bad = _safe_query_check(entry["query"], list(extra_forbidden_tokens) + [entry["file_id"]])
        entry["query_guard"] = "failed:" + bad if bad else "ok"

    legacy_optional: List[Dict[str, Any]] = []
    for lid in legacy_ids:
        track = None
        try:
            track = db.get_track(lid)
        except Exception:  # noqa: BLE001 - missing track is reported, never invented
            track = None
        meta = getattr(track, "metadata", None) if track is not None else None
        legacy_optional.append(
            {
                "file_id": lid,
                "found_in_db": track is not None,
                "artist": str(getattr(meta, "artist", "") or "") if meta is not None else "",
                "title": str(getattr(meta, "title", "") or "") if meta is not None else "",
                "note": (
                    "Optional separate legacy classification regression only; excluded from the BPM/key "
                    "pilot sample. An inherited folder is not a verified subgenre."
                ),
            }
        )

    held_reason_counts = Counter(str(h.get("reason") or "unknown") for h in (selection.get("held") or []))
    shortfall = max(0, limit_int - len(entries))
    return {
        "version": PILOT_SELECT_VERSION,
        "generated_utc": _utc_now(),
        "criteria": {
            "scope": scope,
            "fields": fields,
            "limit": limit_int,
            "deterministic_order": "sha256('serper_pilot:'+file_id)",
            "diversity_buckets": "role x edition(remix/edit vs standard) x previous_failure, genres preferred",
            "exclude_ids_supplied": sorted(exclude),
            "legacy_regression_ids_supplied": legacy_ids,
            "no_network": True,
            "no_paid_calls": True,
        },
        "available_scope": {
            "eligible_tracks": int(selection.get("eligible") or 0),
            "eligible_roles": dict(sorted(eligible_roles.items())),
            "eligible_editions": dict(sorted(prefilter_counts.items())),
            "held_tracks": len(selection.get("held") or []),
            "held_reasons": dict(sorted(held_reason_counts.items())),
            "candidates_after_exclusion": len(candidates),
            "excluded_by_explicit_id": excluded_exact,
            "duplicates_removed": duplicate_count,
            "duplicate_examples": duplicate_examples,
            "selected": len(entries),
            "shortfall_vs_limit": shortfall,
            "shortfall_note": (
                "" if shortfall == 0 else
                "Fewer eligible non-duplicate IDs exist in this database than the requested limit; "
                "no IDs were invented."
            ),
        },
        "selection": entries,
        "legacy_regression_optional": legacy_optional,
    }


def write_ids_file(path: pathlib.Path | str, entries: Sequence[Mapping[str, Any]]) -> pathlib.Path:
    """Write exact IDs, one per line, refusing to overwrite an existing file."""
    target = pathlib.Path(path).expanduser()
    if target.exists():
        raise FileExistsError(f"IDs file already exists (not overwritten): {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    lines = [str(e.get("file_id") or "") for e in entries if str(e.get("file_id") or "").strip()]
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    tmp.replace(target)
    return target


def export_pilot_selection(
    report: Mapping[str, Any],
    *,
    config: Any = None,
    directory: Any = None,
    version: str = "2.2.8.1",
) -> Dict[str, Any]:
    """Export the deterministic pilot selection report using the shared export writer."""
    rows: List[Dict[str, Any]] = []
    for entry in report.get("selection") or []:
        rows.append(dict(entry))
    return write_export_pair(
        "serper_pilot_selection",
        dict(report),
        version=version,
        rows=rows,
        config=config,
        directory=directory,
        manifest=True,
    )
