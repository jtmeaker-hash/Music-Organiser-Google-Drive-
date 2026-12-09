"""Database adapter for the unified authority contract (v2.2.5, Workstream E).

The contract itself is pure. This module is the one place that turns stored rows into contract input,
so every consumer (dashboard, audit, planner, Sheet plan, research plan) reads the same records:

* resolved values and confidence come from the existing completion report, which already reconciles
  the resolver with the stored evidence;
* durable decisions, manual locks and unresolved conflicts come from ``load_field_authority``;
* acoustic evidence comes from ``acoustic_analyses`` and is labelled acoustic, never catalogue;
* pending genre authority comes from the stored provider audit.

Nothing here writes.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from .field_contract import load_field_authority, values_agree

LIBRARY_AUTHORITY_VERSION = "v2.2.5_library_authority"

FIELDS: tuple = ("bpm", "key", "genre", "subgenre")


def _chunks(values: Sequence[str], size: int = 400) -> Iterable[List[str]]:
    for start in range(0, len(values), size):
        yield list(values[start : start + size])


def _track_extras(db: Any, file_ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    """Quarantine, staleness, identity and provider audit for exact file IDs."""
    out: Dict[str, Dict[str, Any]] = {}
    ids = [str(fid) for fid in file_ids if str(fid).strip()]
    if not ids:
        return out
    try:
        with db._get_connection() as conn:
            for chunk in _chunks(ids):
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    "SELECT file_id, artist, title, isrc, duration, quarantined, content_stale, "
                    f"provider_calls_json FROM tracks WHERE file_id IN ({placeholders})",
                    tuple(chunk),
                ).fetchall()
                for row in rows:
                    out[str(row["file_id"])] = {
                        "artist": str(row["artist"] or ""),
                        "title": str(row["title"] or ""),
                        "isrc": str(row["isrc"] or ""),
                        "duration": row["duration"],
                        "quarantined": bool(row["quarantined"]),
                        "content_stale": bool(row["content_stale"]),
                        "provider_calls_json": str(row["provider_calls_json"] or ""),
                    }
    except Exception:  # noqa: BLE001 - a failed read is reported by the caller as unreadable
        return {}
    return out


def _provenance_for(
    field: str,
    *,
    resolved_value: Any,
    durable: Optional[Mapping[str, Any]],
    acoustic: Optional[Mapping[str, Any]],
) -> List[str]:
    """Classify the evidence behind a resolved value.

    An acoustic row that matches the resolved value is acoustic evidence, even when a durable
    decision exists. A durable decision whose reason names a catalogue source is catalogue evidence.
    """
    out: List[str] = []
    row = dict(acoustic or {})
    stored = row.get(field)
    if stored is not None and str(stored).strip() and resolved_value and values_agree(field, stored, resolved_value):
        out.append("local_acoustic")
    reason = str((durable or {}).get("reason") or "").lower()
    if "acoustic" in reason:
        out.append("local_acoustic")
    elif durable:
        out.append("catalogue")
    return sorted(set(out))


def load_authority_records(
    db: Any,
    config: Any,
    *,
    scope: str = "all",
    sheet_values: Optional[Mapping[str, Mapping[str, Any]]] = None,
    limit: int = 0,
) -> Dict[str, Any]:
    """Load contract input records for the library.

    ``sheet_values`` maps a file ID to ``{field: value}`` read from the live Sheet. Without it, the
    Sheet value is empty and a write is proposed only for a resolved value.
    """
    from .completion import build_completion_report

    report = build_completion_report(db, config, scope=scope, include_records=True)
    tracks = list(report.get("tracks") or [])
    if int(limit or 0) > 0:
        tracks = tracks[: int(limit)]
    ids = [str(track.get("file_id") or "") for track in tracks if track.get("file_id")]
    authority = load_field_authority(db, ids)
    extras = _track_extras(db, ids)
    sheet_map = dict(sheet_values or {})

    records: List[Dict[str, Any]] = []
    for track in tracks:
        fid = str(track.get("file_id") or "")
        if not fid:
            continue
        extra = extras.get(fid) or {}
        fields_in = dict(track.get("fields") or {})
        decisions = dict((authority.get("decisions") or {}).get(fid) or {})
        locks = dict((authority.get("locks") or {}).get(fid) or {})
        conflicts = dict((authority.get("conflicts") or {}).get(fid) or {})
        acoustic = dict((authority.get("acoustic") or {}).get(fid) or {})
        sheet_row = dict(sheet_map.get(fid) or {})

        fields: Dict[str, Dict[str, Any]] = {}
        for name in FIELDS:
            entry = dict(fields_in.get(name) or {})
            resolved = entry.get("value") if entry.get("resolved") else ""
            durable = decisions.get(name)
            # A durable decision owns the field even when the resolver has no value for it. The
            # loader reports that value so every consumer sees the same resolved field.
            if not resolved and durable:
                resolved = str(durable.get("value") or "")
            fields[name] = {
                "candidate_value": resolved,
                "confidence": entry.get("confidence") or (durable or {}).get("level"),
                "provenance": _provenance_for(
                    name, resolved_value=resolved, durable=durable, acoustic=acoustic
                ),
                "resolved_value": resolved,
                "durable": durable,
                "manual_lock": locks.get(name),
                "sheet_value": sheet_row.get(name, ""),
                "conflicts": conflicts.get(name) or [],
            }

        identity_verified = bool(extra.get("artist") and extra.get("title")) and not bool(
            extra.get("content_stale")
        )
        pending_genre: List[str] = []
        pending_other: List[str] = []
        try:
            from .eligibility import provider_activity

            activity = provider_activity(
                SimpleNamespace(provider_calls_json=extra.get("provider_calls_json") or "")
            )
            pending_genre = list(activity.get("pending_parent") or [])
            pending_other = list(activity.get("pending_unrelated") or [])
        except Exception:  # noqa: BLE001 - a provider audit is optional context
            pending_genre = []
            pending_other = []

        records.append(
            {
                "file_id": fid,
                "name": track.get("name"),
                "fields": fields,
                "identity_verified": identity_verified,
                "quarantined": bool(extra.get("quarantined")),
                "authority_read_ok": bool(authority.get("complete", True)),
                "pending_genre_authority": pending_genre,
                "pending_unrelated_providers": pending_other,
                "placement": track.get("placement"),
                "location": track.get("location"),
                "research_state": track.get("research_state"),
                "acoustic": acoustic,
            }
        )
    return {
        "version": LIBRARY_AUTHORITY_VERSION,
        "scope": scope,
        "tracks": records,
        "denominator": len(records),
        "authority_tables": dict(authority.get("tables") or {}),
        "authority_complete": bool(authority.get("complete", True)),
        "authority_errors": list(authority.get("errors") or []),
    }


def key_provenance_records(loaded: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Key provenance rows for the correction plan."""
    out: List[Dict[str, Any]] = []
    for record in loaded.get("tracks") or []:
        key = (record.get("fields") or {}).get("key") or {}
        acoustic = record.get("acoustic") or {}
        out.append(
            {
                "file_id": record.get("file_id"),
                "field": "key",
                "value": key.get("resolved_value"),
                "provenance": key.get("provenance") or [],
                "analyzer_version": acoustic.get("analyzer_version"),
                "acoustic_value": acoustic.get("key"),
            }
        )
    return out


def acoustic_plan_records(loaded: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Track rows for the acoustic mode planner."""
    out: List[Dict[str, Any]] = []
    for record in loaded.get("tracks") or []:
        fields = record.get("fields") or {}
        acoustic = record.get("acoustic") or {}
        out.append(
            {
                "file_id": record.get("file_id"),
                "fields": {
                    name: {"resolved": bool((fields.get(name) or {}).get("resolved_value"))}
                    for name in ("bpm", "key")
                },
                "catalogue_sufficient": {
                    name: bool(
                        (fields.get(name) or {}).get("resolved_value")
                        and "local_acoustic" not in ((fields.get(name) or {}).get("provenance") or [])
                    )
                    for name in ("bpm", "key")
                },
                "analysis": acoustic,
            }
        )
    return out


def research_plan_records(loaded: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Track rows for the field-specific research planner."""
    out: List[Dict[str, Any]] = []
    for record in loaded.get("tracks") or []:
        fields = record.get("fields") or {}
        out.append(
            {
                "file_id": record.get("file_id"),
                "fields": {
                    name: {"resolved": bool((fields.get(name) or {}).get("resolved_value"))}
                    for name in FIELDS
                },
                "identity_verified": bool(record.get("identity_verified")),
                "provider_states": {},
                "cache": {},
                "attempts": {},
                "new_strategy": {},
            }
        )
    return out
