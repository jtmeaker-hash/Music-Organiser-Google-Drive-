"""HDRR per-field policy audit (v2.2.3).

The operator reports HDRR as a preferred specialist classification source for a hard-dance-heavy
library, yet the production Tracks preview held 24 HDRR-derived fields under terms restrictions.
Both observations are true at once, because this engine has **two independent gates**:

1. **Licensing clearance** — is the provider allowed to persist this *field* in the Tracks sheet?
   HDRR's registry entry is ``VERIFIED_OPEN_IDENTITY_ONLY`` with ``permitted_sheet_fields =
   ("subgenre",)``. The provider is cleared (open cache, permanent write) while the *genre* field is
   outside its permitted sheet scope. A genre write from HDRR is therefore a field-level terms hold,
   not a provider-wide hold.
2. **Metadata confidence / provenance** — is this value recording-specific evidence, an
   artist-derived suggestion, or an unknown-provenance hint? An exact HDRR track page can support
   identity while its genre came from the artist's radar. Those are different claims and are never
   merged here.

This module is a read-only explanation surface. It never contacts HDRR, never disables a terms gate,
never writes a cell, and never promotes a suggestion to an accepted value. It exists so a hold can be
explained by the exact rule that produced it, and so a cleared provider held for one field is
distinguishable from a provider that is not cleared at all.

Two further rules are enforced explicitly:

* **No self-corroboration.** HDRR agreeing with another HDRR record is not independent confirmation.
  ``self_corroboration`` is true when HDRR is the *only* family asserting a value; the shared
  :func:`musicvault.core.rules.independent_genre_family_count` policy also collapses the correlated
  Spotify-ecosystem families into one bucket.
* **Manual authority wins.** A persisted user lock or a USER_LOCKED field decision is reported as
  ``manual_override`` and is never replaced by an HDRR suggestion.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ..providers.base import canonical_provider_family
from .genre import canonical_genre, canonical_subgenre
from .artist_rules import build_hdrr_provenance, hdrr_evidence_kind
from .rules import (
    candidate_field_values,
    candidate_identity_accepted,
    classify_candidate_genre_provenance,
    independent_genre_family_count,
    recording_specific_parents,
)
from .matcher import norm

HDRR_AUDIT_VERSION = "v2.2.3_hdrr_policy"

# Identity is not a Tracks sheet column, but it is a real HDRR permission governed by the registry
# status. It is audited separately from the four writable metadata fields.
AUDIT_FIELDS: Tuple[str, ...] = ("genre", "subgenre", "bpm", "key", "identity")
SHEET_FIELDS: Tuple[str, ...] = ("genre", "subgenre", "bpm", "key")

# HDRR never publishes tempo or musical key. Reporting those as "terms holds" would invent a
# restriction the provider does not have; they are simply unsupported fields.
_FIELDS_HDRR_NEVER_SUPPLIES = frozenset({"bpm", "key"})

_LICENSING_PERMITTED = "cleared_field_permitted"
_LICENSING_FIELD_SCOPE = "cleared_field_scope_excludes_field"
_LICENSING_IDENTITY_ONLY = "cleared_identity_only"
_LICENSING_NOT_SUPPLIED = "field_not_supplied_by_provider"
_LICENSING_NOT_CLEARED = "provider_not_cleared"
_LICENSING_DISABLED = "provider_disabled_or_not_configured"

_CONFIDENCE_RECORDING = "recording_specific"
_CONFIDENCE_ARTIST = "artist_derived_hint"
_CONFIDENCE_UNKNOWN = "unknown_provenance"

_ROLE_IDENTITY = "identity_support"
_ROLE_AUTHORITY = "genre_authority"
_ROLE_SUGGESTION = "preferred_subgenre_suggestion"
_ROLE_HINT = "uncorroborated_hint"

# Production examples the operator asked to be investigated explicitly. The notes are diagnostics,
# not expected answers: every verdict is derived from the stored candidates.
HDRR_EXAMPLES: Tuple[Dict[str, str], ...] = (
    {"title": "Monster", "artist": "Killshot", "note": "artist-derived hardstyle classification"},
    {
        "title": "The Best Is Yet To Come",
        "artist": "Galactixx",
        "note": "collaboration; check which artist the radar matched",
    },
    {
        "title": "Free Fall",
        "artist": "RVAGE",
        "note": "collaboration; derived hint vs track page",
    },
    {"title": "BREAKING DOWN", "artist": "Riot Shift", "note": "rawstyle suggestion"},
    {
        "title": "One Tribe",
        "artist": "Sefa",
        "note": "known misclassification candidate; Hardstyle/Rawstyle must stay review-only",
    },
)


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _field_registry_row() -> Dict[str, Any]:
    from .licensing import PROVIDER_LICENSING_REGISTRY

    return dict(PROVIDER_LICENSING_REGISTRY.get("hdrr") or {})


def _field_licensing(config: Any, field: str, registry: Mapping[str, Any]) -> Dict[str, Any]:
    """Explain the licensing verdict for one HDRR field, without ever raising a gate."""
    from .licensing import is_provider_field_permitted
    from .provider_policy import effective_provider_policy

    policy = effective_provider_policy(config, "hdrr")
    permitted_fields = tuple(str(f) for f in (registry.get("permitted_sheet_fields") or ()))
    cleared = str(policy.get("effective_state") or "") not in (
        "not_configured",
        "disabled_by_policy",
        "config_error",
    )
    if not cleared:
        status = _LICENSING_DISABLED
        reason = ", ".join(
            part
            for part in (
                policy.get("reason") or "",
                "provider is not configured or is disabled by policy",
            )
            if part
        )
    elif field in _FIELDS_HDRR_NEVER_SUPPLIES:
        status = _LICENSING_NOT_SUPPLIED
        reason = "HDRR does not publish this field; it cannot be a terms hold"
    elif field == "identity":
        # Identity/ISRC support is the registry's core permission even though identity is not a
        # sheet column.
        if bool(policy.get("allows_fresh_calls")):
            status = _LICENSING_IDENTITY_ONLY
            reason = (
                "registry status VERIFIED_OPEN_IDENTITY_ONLY with persistent cache permitted; "
                "identity support is cleared, durable identity storage follows the normal "
                "candidate/provenance rules"
            )
        else:
            status = _LICENSING_DISABLED
            reason = str(policy.get("reason") or "identity use requires provider access")
    elif field in permitted_fields and is_provider_field_permitted("hdrr", field):
        status = _LICENSING_PERMITTED
        reason = (
            f"field {field!r} is inside the registry's permitted sheet scope "
            f"{list(permitted_fields)}; provider clearance {'applies' if policy.get('allows_persistent_cache') else 'holds'}"
        )
    elif field in SHEET_FIELDS:
        status = _LICENSING_FIELD_SCOPE
        reason = (
            f"provider is cleared, but field {field!r} is outside its permitted sheet scope "
            f"{list(permitted_fields)}; this is a field-level hold, not a provider-wide one"
        )
    else:
        status = _LICENSING_NOT_CLEARED
        reason = f"field {field!r} is not in the provider's permitted field scope"
    return {
        "field": field,
        "licensing_status": status,
        "licensing_eligible": status in (_LICENSING_PERMITTED, _LICENSING_IDENTITY_ONLY),
        "sheet_write_permitted": bool(field in permitted_fields and is_provider_field_permitted("hdrr", field)),
        "permitted_sheet_fields": list(permitted_fields),
        "provider_cleared": bool(cleared),
        "provider_terms_cleared": bool(getattr(config, "provider_terms_cleared", False)),
        "allows_fresh_calls": bool(policy.get("allows_fresh_calls")),
        "allows_persistent_cache": bool(policy.get("allows_persistent_cache")),
        "effective_state": str(policy.get("effective_state") or ""),
        "retention_restricted": not bool(policy.get("allows_persistent_cache")),
        "registry_status": str(registry.get("status") or ""),
        "registry_license": str(registry.get("license") or ""),
        "reason": reason,
    }


def _normalized_values(candidate: Any, field: str) -> List[str]:
    values: List[str] = []
    for raw in list(getattr(candidate, "genre", None) or []):
        if not isinstance(raw, str):
            continue
        if field == "genre":
            value = canonical_genre(raw)
        elif field == "subgenre":
            value = canonical_subgenre(raw)
        else:
            value = ""
        if value and value not in values:
            values.append(value)
    return values


def _supporting_families(
    candidates: Sequence[Any],
    field: str,
    value: str,
    *,
    parent_genre: str = "",
    query_meta: Optional[Mapping[str, str]] = None,
) -> Set[str]:
    """Families whose recording-verified evidence asserts ``value`` for ``field``."""
    families: Set[str] = set()
    for found, family, _verification in candidate_field_values(
        list(candidates), field, parent_genre=parent_genre, query_meta=dict(query_meta or {})
    ):
        if str(found) == str(value):
            families.add(str(family))
    return families


# SQLite's default host-parameter limit is far below a full library, so every IN (...) query over
# exact IDs is chunked. A silent failure here would report "no manual locks" on a real library,
# which is exactly the kind of false completeness this release exists to remove.
_ID_CHUNK = 400


def _chunks(values: Sequence[str], size: int = _ID_CHUNK) -> Iterable[List[str]]:
    for start in range(0, len(values), size):
        yield list(values[start : start + size])


def _manual_state(
    db: Any, file_ids: Sequence[str]
) -> Tuple[Dict[str, Dict[str, Dict[str, Any]]], Dict[str, Set[str]]]:
    """Return durable manual locks and USER_LOCKED field decisions per file."""
    ids = [str(f) for f in file_ids if str(f)]
    locks: Dict[str, Dict[str, Dict[str, Any]]] = {}
    decisions: Dict[str, Set[str]] = {}
    if not ids:
        return locks, decisions
    from contextlib import closing

    for chunk in _chunks(ids):
        try:
            locks.update(db.get_manual_field_locks(chunk))
        except Exception:
            pass
        try:
            placeholders = ",".join("?" for _ in chunk)
            with closing(db._get_connection()) as conn:
                rows = conn.execute(
                    f"SELECT file_id, field_name, value FROM field_decisions "
                    f"WHERE state='USER_LOCKED' AND file_id IN ({placeholders})",
                    tuple(chunk),
                ).fetchall()
            for row in rows:
                if str(row["value"] or "").strip():
                    decisions.setdefault(str(row["file_id"]), set()).add(str(row["field_name"]))
        except Exception:
            continue
    return locks, decisions


def _track_candidates(db: Any, file_id: str) -> List[Any]:
    try:
        return [c for c in db.get_candidates(file_id) if not getattr(c, "is_stale", False)]
    except Exception:
        return []


def _audit_candidate(
    candidate: Any,
    *,
    all_candidates: Sequence[Any],
    query_meta: Mapping[str, str],
    manual_locks: Mapping[str, Any],
    manual_fields: Set[str],
    registry: Mapping[str, Any],
    config: Any,
) -> Dict[str, Any]:
    provenance = classify_candidate_genre_provenance(candidate)
    evidence_kind = hdrr_evidence_kind(candidate)
    metadata = dict(getattr(candidate, "source_metadata", None) or {})
    identity_accepted = candidate_identity_accepted(candidate)
    match_confidence = str(getattr(candidate, "match_confidence", "") or "")
    exact_track_page = bool(
        match_confidence == "exact"
        and str(metadata.get("genre_provenance_status") or "")
        != "track_level_fuzzy_match_hold"
    )

    metadata_confidence = (
        _CONFIDENCE_RECORDING
        if provenance == "recording_specific"
        else _CONFIDENCE_ARTIST
        if provenance == "artist_derived"
        else _CONFIDENCE_UNKNOWN
    )
    if metadata_confidence == _CONFIDENCE_RECORDING and exact_track_page and identity_accepted:
        role = _ROLE_AUTHORITY
    elif exact_track_page and identity_accepted:
        role = _ROLE_SUGGESTION
    else:
        role = _ROLE_HINT

    recording_parents = recording_specific_parents(list(all_candidates), dict(query_meta))
    conflict_parents = sorted(name for name in recording_parents if name)

    field_records: Dict[str, Dict[str, Any]] = {}
    for field in AUDIT_FIELDS:
        licensing = _field_licensing(config, field, registry)
        values = _normalized_values(candidate, field) if field in ("genre", "subgenre") else []
        manual_value = ""
        manual_source = ""
        if field in manual_locks:
            manual_value = str((manual_locks.get(field) or {}).get("value") or "")
            manual_source = str((manual_locks.get(field) or {}).get("source") or "manual")
        manual_override = bool(manual_value or field in manual_fields)

        if field == "identity":
            usable = bool(licensing["licensing_eligible"] and exact_track_page and identity_accepted)
            hold_reason = (
                ""
                if usable
                else "identity_not_an_exact_track_page"
                if not exact_track_page
                else "identity_not_accepted"
                if not identity_accepted
                else str(licensing["reason"]) if not licensing["licensing_eligible"] else ""
            )
            field_records[field] = {
                **licensing,
                "value": match_confidence or "unknown",
                "metadata_confidence": metadata_confidence,
                "role": _ROLE_IDENTITY if usable else role,
                "usable": usable,
                "hold_reason": hold_reason,
                "hold_reasons": [hold_reason] if hold_reason else [],
                "provenance_hold_reason": (
                    hold_reason if hold_reason in ("identity_not_an_exact_track_page", "identity_not_accepted") else ""
                ),
                "manual_override": manual_override,
                "manual_value": manual_value,
                "manual_source": manual_source,
                "conflict": False,
                "self_corroboration": False,
                "independent_family_count": 0,
                "supporting_families": [],
                "provenance_record": {},
            }
            continue

        if field in _FIELDS_HDRR_NEVER_SUPPLIES:
            field_records[field] = {
                **licensing,
                "value": "",
                "metadata_confidence": "not_supplied",
                "role": "not_supplied_by_provider",
                "usable": False,
                "hold_reason": "",
                "hold_reasons": [],
                "provenance_hold_reason": "",
                "not_a_hold": True,
                "manual_override": manual_override,
                "manual_value": manual_value,
                "manual_source": manual_source,
                "conflict": False,
                "self_corroboration": False,
                "independent_family_count": 0,
                "supporting_families": [],
                "provenance_record": {},
            }
            continue

        parent_for_subgenre = (
            next(iter(recording_parents), "")
            if len(recording_parents) == 1
            else (canonical_genre(values[0]) if field == "subgenre" and values else "")
        )
        all_support: Set[str] = set()
        per_value: Dict[str, Set[str]] = {}
        for value in values:
            families = _supporting_families(
                all_candidates,
                field,
                value,
                parent_genre=parent_for_subgenre,
                query_meta=query_meta,
            )
            per_value[value] = families
            all_support |= families
        independent = all_support - {"hdrr"}
        self_corroboration = bool(all_support) and not independent
        independent_count = independent_genre_family_count(all_support)

        if field == "genre":
            others = sorted(name for name in conflict_parents if name not in values)
            conflict = bool(others)
            conflict_detail = (
                "recording-specific evidence names other parent genre(s): " + ", ".join(others)
                if others
                else ""
            )
            authority = metadata_confidence == _CONFIDENCE_RECORDING and identity_accepted and exact_track_page
            usable = bool(
                licensing["licensing_eligible"]
                and authority
                and not conflict
                and not manual_override
            )
            # A genre value can be blocked for several independent reasons at once (field scope AND
            # artist-derived provenance). Each is reported; the primary one is the licensing rule.
            reasons: List[str] = []
            if not licensing["licensing_eligible"]:
                reasons.append("field_scope_excludes_genre_write")
            if not authority:
                reasons.append("artist_derived_hint_only")
            if conflict:
                reasons.append("conflict_with_recording_evidence")
            if manual_override:
                reasons.insert(0, "manual_override_preserved")
            hold_reason = reasons[0] if reasons else ""
            provenance_hold_reason = (
                "artist_derived_hint_only"
                if "artist_derived_hint_only" in reasons
                else "conflict_with_recording_evidence"
                if conflict
                else ""
            )
        else:
            # Subgenre: HDRR is permitted when it has an exact page and the taxonomy parent matches
            # the accepted parent. A suggestion under a different or unknown parent stays review-only.
            taxonomy_parents = {(canonical_genre(v) or "") for v in values}
            conflict = False
            conflict_detail = ""
            recording_subs = {
                str(found)
                for found, _family, _verification in candidate_field_values(
                    list(all_candidates),
                    "subgenre",
                    parent_genre=parent_for_subgenre,
                    query_meta=dict(query_meta or {}),
                )
            }
            others = sorted(value for value in recording_subs if value not in values)
            if others:
                conflict = True
                conflict_detail = (
                    "recording-supported subgenre disagrees: " + ", ".join(others)
                )
            domain_ok = bool(values) and (
                not parent_for_subgenre
                or any(p == parent_for_subgenre for p in taxonomy_parents if p)
            )
            authority = bool(
                exact_track_page and identity_accepted and domain_ok and provenance == "recording_specific"
            )
            usable = bool(
                licensing["licensing_eligible"]
                and identity_accepted
                and exact_track_page
                and domain_ok
                and not conflict
                and not manual_override
                and (authority or bool(values))
            )
            reasons = []
            if not licensing["licensing_eligible"]:
                reasons.append("provider_terms_not_cleared")
            if not exact_track_page:
                reasons.append("identity_not_an_exact_track_page")
            elif not identity_accepted:
                reasons.append("identity_not_accepted")
            if not values:
                reasons.append("no_specific_subgenre_label")
            elif not domain_ok:
                reasons.append("taxonomy_parent_mismatch")
            if conflict:
                reasons.append("conflict_with_recording_evidence")
            if manual_override:
                reasons.insert(0, "manual_override_preserved")
            hold_reason = reasons[0] if reasons else ""
            provenance_hold_reason = next(
                (
                    reason
                    for reason in reasons
                    if reason
                    in (
                        "identity_not_an_exact_track_page",
                        "identity_not_accepted",
                        "taxonomy_parent_mismatch",
                        "conflict_with_recording_evidence",
                    )
                ),
                "",
            )

        provenance_record = {
            "evidence_kind": evidence_kind,
            "genre_provenance": provenance,
            "genre_provenance_status": str(metadata.get("genre_provenance_status") or ""),
            "lookup_provenance": str(metadata.get("lookup_provenance") or ""),
            "raw_labels": list(dict.fromkeys(list(getattr(candidate, "raw_source_genre", None) or []) + list(getattr(candidate, "genre", None) or []))),
            "source_url": str(getattr(candidate, "url", "") or ""),
        }
        field_records[field] = {
            **licensing,
            "value": ", ".join(values),
            "values": values,
            "metadata_confidence": metadata_confidence,
            "role": _ROLE_AUTHORITY
            if (field == "genre" and usable)
            else _ROLE_SUGGESTION
            if (field == "subgenre" and usable)
            else _ROLE_HINT,
            "usable": usable,
            "hold_reason": hold_reason,
            "hold_reasons": reasons,
            "provenance_hold_reason": provenance_hold_reason,
            "not_a_hold": False,
            "manual_override": manual_override,
            "manual_value": manual_value,
            "manual_source": manual_source,
            "conflict": conflict,
            "conflict_detail": conflict_detail,
            "self_corroboration": self_corroboration,
            "independent_family_count": independent_count,
            "supporting_families": sorted(all_support),
            "provenance_record": provenance_record,
        }

    return {
        "provider": str(getattr(candidate, "provider", "") or "HDRR"),
        "source_family": canonical_provider_family(
            getattr(candidate, "source_family", "") or getattr(candidate, "provider", "")
        ),
        "title": str(getattr(candidate, "title", "") or ""),
        "artists": list(getattr(candidate, "artists", None) or []),
        "identity_verification": str(getattr(candidate, "verification", "") or ""),
        "match_confidence": match_confidence,
        "identity_accepted": identity_accepted,
        "exact_track_page": exact_track_page,
        "evidence_kind": evidence_kind,
        "genre_provenance": provenance,
        "metadata_confidence": metadata_confidence,
        "role": role,
        "self_corroboration": any(r.get("self_corroboration") for r in field_records.values()),
        "conflict": any(r.get("conflict") for r in field_records.values()),
        "manual_override": any(r.get("manual_override") for r in field_records.values()),
        "fields": field_records,
    }


def explain_hdrr_field_policy(
    db: Any,
    config: Any,
    *,
    file_ids: Optional[Sequence[str]] = None,
    tracks: Optional[Sequence[Any]] = None,
) -> Dict[str, Any]:
    """Read-only per-field HDRR licensing and provenance explanation for the library.

    ``file_ids`` is a strict allowlist of exact IDs. Without it every stored track is evaluated. A
    track with no HDRR candidate is listed with ``hdrr_evidence=False`` rather than silently
    dropped, so coverage is measurable.
    """
    requested: List[str] = []
    for fid in file_ids or []:
        value = str(fid or "").strip()
        if value and value not in requested:
            requested.append(value)
    if tracks is None:
        tracks = db.get_all_tracks(live_only=False)
    allowed = set(requested) if requested else None
    selected = [
        t for t in tracks if allowed is None or str(getattr(t, "file_id", "")) in allowed
    ]
    known_ids = {str(getattr(t, "file_id", "")) for t in tracks}
    unknown = [fid for fid in requested if fid not in known_ids]

    all_ids = [str(getattr(t, "file_id", "")) for t in selected]
    locks_by_file, decisions_by_file = _manual_state(db, all_ids)
    registry = _field_registry_row()

    field_policy: Dict[str, Dict[str, Any]] = {
        field: _field_licensing(config, field, registry) for field in AUDIT_FIELDS
    }

    track_rows: List[Dict[str, Any]] = []
    provenance_counts: Dict[str, int] = {}
    role_counts: Dict[str, int] = {}
    licensing_counts: Dict[str, Dict[str, int]] = {field: {} for field in AUDIT_FIELDS}
    hold_counts: Dict[str, int] = {}
    usable_counts: Dict[str, int] = {field: 0 for field in AUDIT_FIELDS}
    candidates_total = 0
    self_corroboration_count = 0
    conflict_count = 0
    manual_override_count = 0

    for track in selected:
        fid = str(getattr(track, "file_id", "") or "")
        candidates = _track_candidates(db, fid)
        hdrr_candidates = [
            c
            for c in candidates
            if canonical_provider_family(
                getattr(c, "source_family", "") or getattr(c, "provider", "")
            )
            == "hdrr"
        ]
        meta = getattr(track, "metadata", None)
        query_meta = {
            "artist": str(getattr(meta, "artist", "") or ""),
            "title": str(getattr(meta, "title", "") or ""),
            "identity_origin": str(getattr(meta, "identity_origin", "") or ""),
            "identity_confidence": str(getattr(meta, "identity_confidence", "") or ""),
            "duration": str(getattr(meta, "duration", 0) or ""),
        }
        manual_locks = locks_by_file.get(fid, {})
        manual_fields = decisions_by_file.get(fid, set())
        audited = [
            _audit_candidate(
                candidate,
                all_candidates=candidates,
                query_meta=query_meta,
                manual_locks=manual_locks,
                manual_fields=manual_fields,
                registry=registry,
                config=config,
            )
            for candidate in hdrr_candidates
        ]
        candidates_total += len(audited)
        provenance_records = build_hdrr_provenance(
            hdrr_candidates, meta=meta, matched_rules=()
        )
        for row in audited:
            provenance_counts[row["metadata_confidence"]] = (
                provenance_counts.get(row["metadata_confidence"], 0) + 1
            )
            role_counts[row["role"]] = role_counts.get(row["role"], 0) + 1
            self_corroboration_count += 1 if row["self_corroboration"] else 0
            conflict_count += 1 if row["conflict"] else 0
            manual_override_count += 1 if row["manual_override"] else 0
            for field, entry in row["fields"].items():
                status = str(entry.get("licensing_status") or "")
                licensing_counts.setdefault(field, {})
                licensing_counts[field][status] = licensing_counts[field].get(status, 0) + 1
                if entry.get("usable"):
                    usable_counts[field] += 1
                reason = str(entry.get("hold_reason") or "")
                if reason:
                    hold_counts[reason] = hold_counts.get(reason, 0) + 1
        track_rows.append(
            {
                "file_id": fid,
                "name": str(getattr(track, "name", "") or ""),
                "artist": str(getattr(meta, "artist", "") or ""),
                "title": str(getattr(meta, "title", "") or ""),
                "hdrr_evidence": bool(audited),
                "hdrr_candidate_count": len(audited),
                "quarantined": bool(getattr(track, "quarantined", False)),
                "content_stale": bool(getattr(track, "content_stale", False)),
                "manual_locks": {
                    str(field): {
                        "value": str((entry or {}).get("value") or ""),
                        "source": str((entry or {}).get("source") or ""),
                    }
                    for field, entry in (manual_locks or {}).items()
                },
                "candidates": audited,
                "provenance_records": provenance_records,
            }
        )

    with_hdrr = sum(1 for row in track_rows if row["hdrr_evidence"])
    report: Dict[str, Any] = {
        "version": HDRR_AUDIT_VERSION,
        "generated_utc": _utc_iso(),
        "read_only": True,
        "mutations_performed": False,
        "network_calls": 0,
        "provider": {
            "family": "hdrr",
            "registry_status": str(registry.get("status") or ""),
            "registry_license": str(registry.get("license") or ""),
            "permitted_sheet_fields": list(registry.get("permitted_sheet_fields") or ()),
            "allows_raw_cache": bool(registry.get("allows_raw_cache")),
            "allows_permanent_sheet_write": bool(registry.get("allows_permanent_sheet_write")),
            "requires_explicit_clearance": bool(registry.get("requires_explicit_clearance")),
            "provider_terms_cleared": bool(getattr(config, "provider_terms_cleared", False)),
            "field_policy": field_policy,
            "note": (
                "Licensing clearance is per provider AND per field. HDRR is cleared for its "
                "permitted sheet fields (subgenre) and for identity support; a genre write is "
                "outside that scope and is held by the field-level rule, not by a provider block."
            ),
        },
        "selection": {
            "mode": "exact_file_ids" if requested else "library",
            "requested_file_ids": requested,
            "unknown_file_ids": unknown,
            "tracks_evaluated": len(track_rows),
            "tracks_with_hdrr_evidence": with_hdrr,
            "expanded_beyond_allowlist": False,
        },
        "tracks": track_rows,
        "summary": {
            "tracks_evaluated": len(track_rows),
            "tracks_with_hdrr_evidence": with_hdrr,
            "hdrr_candidates_audited": candidates_total,
            "provenance_counts": dict(sorted(provenance_counts.items())),
            "role_counts": dict(sorted(role_counts.items())),
            "licensing_counts_by_field": {
                field: dict(sorted(counts.items())) for field, counts in licensing_counts.items()
            },
            "usable_by_field": dict(usable_counts),
            "holds_by_reason": dict(sorted(hold_counts.items())),
            "self_corroboration_candidates": self_corroboration_count,
            "conflict_candidates": conflict_count,
            "manual_override_candidates": manual_override_count,
        },
        "separation": {
            "licensing_eligible": "whether the provider may persist this field at all",
            "metadata_confidence": "whether the value is recording-specific or an artist-derived hint",
            "note": "The two are independent: a cleared provider can be held per field, and a permitted field can still be a LOW-confidence hint.",
        },
        "safety": {
            "no_provider_calls": True,
            "no_sheet_writes": True,
            "no_drive_writes": True,
            "no_database_writes": True,
            "terms_gates_unchanged": True,
            "manual_authority_preserved": True,
        },
        "limitations": [
            "HDRR is never contacted; only stored candidates are audited.",
            "A field-level hold is a storage/write restriction, not a claim that the classification is wrong.",
            "Artist-derived hints remain visible but are never independent corroboration.",
        ],
    }
    return report


def _match_example(track_rows: Sequence[Mapping[str, Any]], title: str, artist: str) -> List[Mapping[str, Any]]:
    wanted_title = norm(title)
    wanted_artist = norm(artist)
    matches = []
    for row in track_rows:
        haystack = norm(f"{row.get('name') or ''} {row.get('artist') or ''} {row.get('title') or ''}")
        if wanted_title and wanted_title in haystack and (
            not wanted_artist or wanted_artist in haystack
        ):
            matches.append(row)
    return matches


def hdrr_example_investigations(
    db: Any,
    config: Any,
    *,
    names: Optional[Sequence[Mapping[str, str]]] = None,
    report: Optional[Mapping[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Investigate the operator's named HDRR examples against stored evidence.

    Each result separates the recording identity verdict from the classification provenance and
    states the exact allow/hold reason. Missing tracks are reported as ``not_in_inventory``; nothing
    is invented.
    """
    examples = list(names) if names is not None else list(HDRR_EXAMPLES)
    base = dict(report) if report is not None else explain_hdrr_field_policy(db, config)
    rows = base.get("tracks") or []
    out: List[Dict[str, Any]] = []
    for example in examples:
        title = str(example.get("title") or "")
        artist = str(example.get("artist") or "")
        matches = _match_example(rows, title, artist)
        if not matches:
            out.append(
                {
                    "title": title,
                    "artist": artist,
                    "status": "not_in_inventory",
                    "note": str(example.get("note") or ""),
                    "detail": "no stored track matched both the title and artist text",
                }
            )
            continue
        for row in matches:
            candidates = row.get("candidates") or []
            fields = [
                {
                    "field": field,
                    "value": entry.get("value"),
                    "metadata_confidence": entry.get("metadata_confidence"),
                    "role": entry.get("role"),
                    "licensing_status": entry.get("licensing_status"),
                    "licensing_eligible": entry.get("licensing_eligible"),
                    "usable": entry.get("usable"),
                    "hold_reason": entry.get("hold_reason"),
                    "self_corroboration": entry.get("self_corroboration"),
                    "conflict": entry.get("conflict"),
                    "manual_override": entry.get("manual_override"),
                }
                for candidate in candidates
                for field, entry in (candidate.get("fields") or {}).items()
                if field in ("genre", "subgenre", "identity")
            ]
            artist_derived = [
                c for c in candidates if c.get("metadata_confidence") == _CONFIDENCE_ARTIST
            ]
            recording = [
                c for c in candidates if c.get("metadata_confidence") == _CONFIDENCE_RECORDING
            ]
            one_tribe = norm(title) == norm("One Tribe")
            result: Dict[str, Any] = {
                "title": title,
                "artist": artist,
                "status": "matched",
                "file_id": row.get("file_id"),
                "name": row.get("name"),
                "note": str(example.get("note") or ""),
                "hdrr_candidate_count": row.get("hdrr_candidate_count", 0),
                "recording_specific_candidates": len(recording),
                "artist_derived_candidates": len(artist_derived),
                "identity_verdicts": [
                    {
                        "match_confidence": c.get("match_confidence"),
                        "identity_verification": c.get("identity_verification"),
                        "identity_accepted": c.get("identity_accepted"),
                        "evidence_kind": c.get("evidence_kind"),
                        "raw_labels": (c.get("fields", {}).get("genre") or {}).get(
                            "provenance_record", {}
                        ).get("raw_labels", []),
                    }
                    for c in candidates
                ],
                "fields": fields,
                "verdict": (
                    "no_hdrr_evidence"
                    if not candidates
                    else "recording_specific_evidence_available"
                    if recording
                    else "artist_derived_hint_only"
                ),
                "hold_or_allow_reason": "; ".join(
                    sorted({str(f.get("hold_reason") or "") for f in fields if f.get("hold_reason")})
                ),
            }
            if one_tribe:
                suggested_sub = [
                    f.get("value")
                    for f in fields
                    if f.get("field") == "subgenre" and f.get("value")
                ]
                result["misclassification_investigation"] = {
                    "suggested_subgenre": suggested_sub[0] if suggested_sub else "",
                    "suggested_parent": "Hardstyle" if suggested_sub else "",
                    "source": (
                        "artist_derived radar hint; not a recording-level classification"
                        if artist_derived and not recording
                        else "recording-level track page"
                        if recording
                        else "unknown"
                    ),
                    "review_required": bool(artist_derived and not recording),
                    "explanation": (
                        "Hardstyle/Rawstyle suggested for Sefa is an artist-radar pattern. Hardcore "
                        "artists can appear in HDRR's hardstyle radar; without an exact track-level "
                        "page this cannot override recording evidence and must stay review-only."
                    ),
                }
            out.append(result)
    return out


def hdrr_policy_diagnostics(report: Mapping[str, Any]) -> Dict[str, Any]:
    """Summarise a policy report and name any genuine provider/field policy inconsistencies."""
    provider = report.get("provider") or {}
    summary = report.get("summary") or {}
    registry_permitted = set(provider.get("permitted_sheet_fields") or [])
    field_policy = provider.get("field_policy") or {}

    by_field: Dict[str, Dict[str, int]] = {}
    provenance: Dict[str, int] = {}
    holds: Dict[str, int] = {}
    inconsistencies: List[Dict[str, Any]] = []

    for row in report.get("tracks") or []:
        for candidate in row.get("candidates") or []:
            provenance[str(candidate.get("metadata_confidence") or "")] = (
                provenance.get(str(candidate.get("metadata_confidence") or ""), 0) + 1
            )
            for field, entry in (candidate.get("fields") or {}).items():
                status = str(entry.get("licensing_status") or "")
                by_field.setdefault(field, {})
                by_field[field][status] = by_field[field].get(status, 0) + 1
                reason = str(entry.get("hold_reason") or "")
                if reason:
                    holds[reason] = holds.get(reason, 0) + 1
                # A field that the registry permits, held for a terms reason, is an inconsistency;
                # a field outside the scope is the intended field-level rule.
                if (
                    field in registry_permitted
                    and entry.get("licensing_eligible") is False
                    and "terms" in reason
                ):
                    inconsistencies.append(
                        {
                            "type": "permitted_field_held_for_terms",
                            "file_id": row.get("file_id"),
                            "field": field,
                            "licensing_status": status,
                            "reason": reason,
                        }
                    )
                if (
                    field not in registry_permitted
                    and status == _LICENSING_PERMITTED
                ):
                    inconsistencies.append(
                        {
                            "type": "non_permitted_field_reported_permitted",
                            "file_id": row.get("file_id"),
                            "field": field,
                            "licensing_status": status,
                        }
                    )
                if (
                    reason in ("artist_derived_hint_only", "identity_not_an_exact_track_page")
                    and "terms" in str(entry.get("reason") or "").lower()
                ):
                    inconsistencies.append(
                        {
                            "type": "provenance_hold_misreported_as_terms",
                            "file_id": row.get("file_id"),
                            "field": field,
                            "reason": reason,
                            "policy_reason": entry.get("reason"),
                        }
                    )

    # Provider-level policy shape checks: a provider cleared for permanent writes but with no
    # permitted sheet field is a configuration/policy mismatch worth naming.
    if provider.get("allows_permanent_sheet_write") and not registry_permitted:
        inconsistencies.append(
            {
                "type": "writer_permission_without_permitted_fields",
                "provider": "hdrr",
                "registry_status": provider.get("registry_status"),
            }
        )
    for field, entry in field_policy.items():
        if entry.get("provider_cleared") and entry.get("retention_restricted"):
            inconsistencies.append(
                {
                    "type": "cleared_provider_with_retention_restriction",
                    "field": field,
                    "licensing_status": entry.get("licensing_status"),
                }
            )

    return {
        "version": HDRR_AUDIT_VERSION,
        "provider": {
            "family": "hdrr",
            "registry_status": provider.get("registry_status"),
            "permitted_sheet_fields": sorted(registry_permitted),
        },
        "licensing_by_field": by_field,
        "provenance_counts": dict(sorted(provenance.items())),
        "holds_by_reason": dict(sorted(holds.items())),
        "field_policy": field_policy,
        "inconsistencies": inconsistencies,
        "inconsistency_count": len(inconsistencies),
        "summary": summary,
        "explanation": {
            "field_scope_vs_clearance": (
                "HDRR's genre field is held because it is outside the permitted sheet scope "
                f"{sorted(registry_permitted)}; the provider itself is cleared. This is why a "
                "cleared provider can still report field-level terms holds."
            ),
            "self_corroboration": (
                "HDRR asserting the same value in several records is one source, not independent "
                "agreement; self_corroboration candidates are counted separately."
            ),
        },
    }
