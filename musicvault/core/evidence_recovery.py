"""v2.2.3 cached-evidence recovery (read-only classification, local-only apply).

The engine already stores far more evidence than it transfers: candidates collected before a
research run was deferred, accepted values that were never written to the Sheet, values written
under an older resolver, local-acoustic results from a previous analyzer version and rows that keep
re-entering the backlog. Re-collecting that evidence costs provider quota and changes nothing.

This module turns the stored evidence into an explicit, deterministic recovery plan:

* :func:`classify_evidence_reuse` attributes *why* each field was not usable/transferred. Every
  ``(file_id, field)`` pair gets exactly **one** primary category plus optional secondary reasons,
  so category counts never double count the same field.
* :func:`build_recovery_plan` produces a read-only plan with a canonical SHA-256 over the exact
  scope, requested fields and every proposed value. No value is invented: an accepted value must
  come from the shared resolver (``build_track_proposal`` + ``field_decision``) over usable stored
  candidates, or from independent corroboration of the same value.
* :func:`apply_recovery_plan` writes the approved accepted values into the engine's local metadata
  authority (``field_decisions``, the table coverage/routing/preview read) and journals each file
  first. It performs **no** Sheet write, no Drive call, no provider call, never deletes a cache and
  never resets a research status, so resuming a research run is unaffected.

Protected values are never rewritten: a field with a manual lock or an existing
``USER_LOCKED``/``HIGH_LOCKED``/``VERIFIED`` decision is reported as protected and left untouched.
A stale local-acoustic analysis is never reused as accepted evidence; it is reported as
``stale_acoustic_version`` so the operator can schedule a targeted reanalysis instead.

Sheet proposals are exported in the plan (``sheet_proposals``) for the master Sheet write workflow;
they are *proposals only* and are never written here.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ..db import Database
from .acoustic_evidence import candidate_field_compatibility
from .artist_rules import load_artist_rules
from .coverage import MANUAL_STATES, _disabled_families
from .genre import canonical_genre, canonical_subgenre
from .library_scope import membership_sql_literal, normalize_scope
from .matcher import format_display_bpm, normalize_key_to_camelot
from .routing import candidate_exclusions
from .rules import (
    bpm_measurement_value,
    build_track_proposal,
    candidate_field_values,
    cluster_bpm_candidates,
    field_decision,
    hdrr_policy_from_config,
    independent_genre_family_count,
)
from .validation import DEFAULT_MAX_ATTEMPTS, research_state

EVIDENCE_RECOVERY_VERSION = "v2.2.3"
CLASSIFICATION_MODE = "evidence_reuse_classification"
PLAN_MODE = "metadata_evidence_recovery_plan"
JOURNAL_KIND = "metadata_evidence_recovery"
JOURNAL_VERSION = 1

FIELD_ORDER = ("genre", "subgenre", "bpm", "key")
_LEVEL_RANK = {"HIGH": 2, "MEDIUM": 1, "LOW": 0, "": 0}

CATEGORY_ACCEPTED_NOT_IN_SHEET = "accepted_not_in_sheet"
CATEGORY_SHEET_VALUE_ABSENT_LOCALLY = "sheet_value_absent_locally"
CATEGORY_DEFERRED_RESEARCH = "deferred_research_evidence_available"
CATEGORY_STALE_RESOLVER = "stale_resolver_decision"
CATEGORY_PROVIDER_DISAGREEMENT = "provider_disagreement_resolvable"
CATEGORY_STALE_ACOUSTIC = "stale_acoustic_version"
CATEGORY_REPEATED_BACKLOG = "repeated_backlog_reentry"
CATEGORY_NO_USABLE_EVIDENCE = "no_usable_evidence"
# Additional attribution (not one of the eight recovery reasons): a field whose authoritative
# manual/verified value disagrees with cached evidence. Reported, never promoted.
CATEGORY_PROTECTED_MANUAL = "protected_manual_value"
# A track whose stored evidence could not be evaluated at all. The track is excluded from the plan
# and named in ``errors``; the rest of the library is still classified.
CATEGORY_CLASSIFICATION_ERROR = "classification_error_excluded"

CATEGORIES = (
    CATEGORY_ACCEPTED_NOT_IN_SHEET,
    CATEGORY_SHEET_VALUE_ABSENT_LOCALLY,
    CATEGORY_DEFERRED_RESEARCH,
    CATEGORY_STALE_RESOLVER,
    CATEGORY_PROVIDER_DISAGREEMENT,
    CATEGORY_STALE_ACOUSTIC,
    CATEGORY_REPEATED_BACKLOG,
    CATEGORY_NO_USABLE_EVIDENCE,
    CATEGORY_PROTECTED_MANUAL,
    CATEGORY_CLASSIFICATION_ERROR,
)

# States that represent an existing human/engine-verified decision. Recovery may read them but
# never rewrites them; only rows this module owns (reason prefix below) are refreshed.
PROTECTED_STATES = {"USER_LOCKED", "HIGH_LOCKED", "VERIFIED"} | (set(MANUAL_STATES) - {"ACCEPTED"})
RECOVERY_REASON_PREFIX = "evidence_recovery:"
ACCEPTED_STATE = "ACCEPTED"

RECORDING_VERIFICATIONS = ("ISRC supported", "Duration supported")


# ---------------------------------------------------------------------------------------------
# Small deterministic helpers
# ---------------------------------------------------------------------------------------------


def _utc_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(payload: Any) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _norm(value: Any) -> str:
    return str(value or "").strip()


def _field_value(field: str, raw: Any) -> str:
    """Normalise one raw value into the engine's display vocabulary (never invents a value)."""
    if raw in (None, "", "CONFLICT"):
        return ""
    if field == "bpm":
        return format_display_bpm(raw)
    if field == "key":
        return normalize_key_to_camelot(raw)
    if field == "genre":
        return canonical_genre(str(raw))
    if field == "subgenre":
        return canonical_subgenre(str(raw))
    return str(raw).strip()


def _same_value(field: str, left: Any, right: Any) -> bool:
    a = _field_value(field, left)
    b = _field_value(field, right)
    if field == "bpm":
        return bool(a) and bool(b) and a == b
    return a.casefold() == b.casefold() if a or b else True


def _normalise_fields(fields: Optional[Iterable[str]]) -> List[str]:
    if fields is None:
        return list(FIELD_ORDER)
    wanted = [str(f).strip().lower() for f in fields if str(f).strip()]
    unknown = sorted(set(wanted) - set(FIELD_ORDER))
    if not wanted or unknown:
        raise ValueError(
            f"Unsupported recovery field(s): {unknown or 'none'}; expected a subset of {list(FIELD_ORDER)}."
        )
    return [f for f in FIELD_ORDER if f in set(wanted)]


def _sheet_field(row: Mapping[str, Any], field: str) -> str:
    """Read one field from a normalised-or-raw Sheet row mapping."""
    aliases = {
        "genre": ("genre", "Genre"),
        "subgenre": ("subgenre", "Subgenre", "Sub Genre"),
        "bpm": ("bpm", "BPM"),
        "key": ("key", "Key"),
    }.get(field, (field,))
    lowered = {str(k).strip().casefold(): v for k, v in (row or {}).items()}
    for alias in aliases:
        if alias.casefold() in lowered:
            return _norm(lowered[alias.casefold()])
    return ""


def _sheet_snapshot(sheet_rows: Optional[Any]) -> Dict[str, Dict[str, Any]]:
    """Accept ``{file_id: {field: value}}`` or a list of row dicts with a Drive ID column."""
    if not sheet_rows:
        return {}
    if isinstance(sheet_rows, Mapping):
        return {str(fid): dict(row or {}) for fid, row in sheet_rows.items() if str(fid)}
    out: Dict[str, Dict[str, Any]] = {}
    for row in sheet_rows:
        if not isinstance(row, Mapping):
            continue
        fid = _norm(row.get("file_id") or row.get("Drive ID") or row.get("drive_id"))
        if fid:
            out[fid] = dict(row)
    return out


# ---------------------------------------------------------------------------------------------
# Stored-evidence readers (no network, no writes)
# ---------------------------------------------------------------------------------------------


def _scope_file_ids(db: Database, scope: Any) -> Optional[Set[str]]:
    """IDs in scope from ``root_membership``; ``None`` means "use every stored track".

    A pre-membership database (or one whose membership was never built) has no root contract to
    filter on, exactly like the parent-route planner. Reporting an empty library in that case would
    hide every stored candidate, so the whole inventory is evaluated instead.
    """
    canonical = normalize_scope(scope)
    try:
        conn = db._get_connection()
    except Exception:
        return None
    with closing(conn):
        try:
            table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='root_membership'"
            ).fetchone()
            if not table:
                return None
            if not int(conn.execute("SELECT COUNT(*) FROM root_membership").fetchone()[0] or 0):
                return None
            where = membership_sql_literal(canonical, table_alias="t")
            rows = conn.execute(
                f"SELECT t.file_id FROM tracks t WHERE t.quarantined = 0 AND {where}"
            ).fetchall()
            return {str(r[0]) for r in rows}
        except Exception:
            return None


def _existing_decisions(db: Database, file_ids: Sequence[str]) -> Dict[str, Dict[str, Dict[str, Any]]]:
    ids = [str(f) for f in file_ids if str(f)]
    if not ids:
        return {}
    out: Dict[str, Dict[str, Dict[str, Any]]] = {}
    try:
        with closing(db._get_connection()) as conn:
            rows = conn.execute(
                "SELECT * FROM field_decisions WHERE file_id IN ("
                + ",".join("?" for _ in ids)
                + ")",
                ids,
            ).fetchall()
    except Exception:
        return {}
    for row in rows:
        record = dict(row)
        field = str(record.get("field_name") or "").strip().lower()
        if field:
            out.setdefault(str(record.get("file_id") or ""), {})[field] = record
    # A durable manual lock is authoritative even when no field_decision row exists yet.
    try:
        locks = db.get_manual_field_locks(ids)
    except Exception:
        locks = {}
    for fid, fields in (locks or {}).items():
        for field, lock in (fields or {}).items():
            if not lock:
                continue
            out.setdefault(str(fid), {})[str(field).lower()] = {
                "file_id": str(fid),
                "field_name": str(field).lower(),
                "value": str(lock.get("value") or ""),
                "level": "HIGH",
                "state": "USER_LOCKED",
                "reason": "durable_manual_field_lock",
                "updated_utc": str(lock.get("updated_utc") or ""),
            }
    return out


def _stale_acoustic_fields(db: Database, track: Any, candidates: Sequence[Any]) -> Dict[str, str]:
    """Field names whose only local-acoustic evidence is from a stale analyzer/content version."""
    stale: Dict[str, str] = {}
    analysis = None
    try:
        analysis = db.get_acoustic_analysis(track.file_id)
    except Exception:
        analysis = None
    if analysis:
        compatibility = candidate_field_compatibility({"analyzer_version": analysis.get("analyzer_version")})
        content_version = _norm(analysis.get("content_version"))
        if content_version and _norm(track.metadata.version) and content_version != _norm(track.metadata.version):
            for field in ("bpm", "key"):
                stale[field] = "analysis_content_version_changed"
        for field in ("bpm", "key"):
            if not compatibility.get(field, True):
                stale[field] = "analysis_analyzer_version_outdated"
    for candidate in candidates:
        family = str(getattr(candidate, "source_family", "") or getattr(candidate, "provider", "")).casefold()
        if "acoustic" not in family:
            continue
        meta = getattr(candidate, "source_metadata", None) or {}
        compatibility = candidate_field_compatibility(meta)
        for field in ("bpm", "key"):
            if not compatibility.get(field, True):
                stale.setdefault(field, "candidate_analyzer_version_outdated")
    return stale


def _malformed_measurement(measurement: Any, index: int) -> Dict[str, Any]:
    """Describe one stored measurement that carries no usable numeric BPM (never invents one)."""
    if isinstance(measurement, Mapping):
        representation = "{" + ", ".join(sorted(str(k) for k in measurement)) + "}"
    else:
        representation = repr(measurement)
    return {
        "index": index,
        "value_type": type(measurement).__name__,
        "representation": representation[:120],
    }


def _disagreement_values(
    field: str,
    usable: Sequence[Any],
    proposal: Mapping[str, Any],
) -> Tuple[List[str], str, List[Dict[str, Any]]]:
    """Distinct recording-specific values, one corroborated value, and excluded measurements.

    ``cluster_bpm_candidates`` returns structured measurements (``family``/``raw_bpm``/
    ``verification``), so BPM numbers are read through :func:`bpm_measurement_value`. A measurement
    with no usable numeric ``raw_bpm`` is reported in the third element and never counted as
    evidence, so one malformed entry cannot crash the classification of a whole library.
    """
    query_meta = proposal.get("_query_meta")
    parent = _field_value("genre", proposal.get("genre"))
    if field == "bpm":
        info = cluster_bpm_candidates(
            list(usable),
            meta=None,
            parent_genre=parent,
            subgenre=_field_value("subgenre", proposal.get("subgenre")),
            query_meta=query_meta,
        )
        values: Set[str] = set()
        excluded: List[Dict[str, Any]] = []
        for index, measurement in enumerate(info.get("raw_measurements") or []):
            value = bpm_measurement_value(measurement)
            if value is None:
                excluded.append(_malformed_measurement(measurement, index))
                continue
            values.add(str(int(round(value))))
        corroborated = ""
        if info.get("status") != "conflict" and info.get("display_int") and len(info.get("families") or set()) >= 2:
            corroborated = str(int(info["display_int"]))
        return sorted(values), corroborated, excluded
    matched = candidate_field_values(list(usable), field, parent_genre=parent, query_meta=query_meta)
    grouped: Dict[str, Set[str]] = {}
    for value, family, _status in matched:
        normalised = _field_value(field, value)
        if normalised:
            grouped.setdefault(normalised, set()).add(str(family or "unknown"))
    values = sorted(grouped)
    best_value, best_families = "", 0
    for value, families in grouped.items():
        independent = independent_genre_family_count(families)
        if independent > best_families:
            best_value, best_families = value, independent
    corroborated = best_value if best_families >= 2 else ""
    return values, corroborated, []


def _entry(
    track: Any,
    field: str,
    category: str,
    *,
    value: str = "",
    level: str = "LOW",
    reason: str = "",
    sheet_value: str = "",
    local_value: str = "",
    reusable: bool = False,
    provenance: Optional[Sequence[str]] = None,
    secondary: Optional[Sequence[str]] = None,
    blocks: Optional[Sequence[str]] = None,
    detail: str = "",
) -> Dict[str, Any]:
    return {
        "file_id": str(track.file_id),
        "name": str(getattr(track, "name", "") or ""),
        "field": field,
        "category": category,
        "cached_value": value,
        "accepted_value": value if reusable else "",
        "confidence": level,
        "reason": reason,
        "sheet_value": sheet_value,
        "local_value": local_value,
        "reusable": bool(reusable),
        "provenance": sorted({str(p) for p in (provenance or []) if str(p)}),
        "secondary_reasons": [str(s) for s in (secondary or [])],
        "blocks": [str(b) for b in (blocks or [])],
        "detail": detail,
    }


# ---------------------------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------------------------


def _classify_track(
    db: Database,
    config: Any,
    track: Any,
    *,
    fields: Sequence[str],
    manual: Mapping[str, Mapping[str, Any]],
    sheet: Optional[Mapping[str, Any]],
    sheet_available: bool,
    artist_rules: Any,
    hdrr_policy: Mapping[str, Any],
    disabled: Set[str],
    now_iso: str,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    all_candidates = db.get_candidates(track.file_id, include_stale=True)
    usable, excluded = candidate_exclusions(track, all_candidates, disabled_families=disabled)
    state, state_reason = research_state(track, now_iso=now_iso, max_attempts=DEFAULT_MAX_ATTEMPTS)
    research_complete = state == "complete"
    repeated_backlog = bool(
        not research_complete
        and (int(track.research_attempts or 0) >= 2 or int(track.research_deferrals or 0) > 0)
    )
    research_secondary = []
    if not research_complete:
        research_secondary.append(CATEGORY_DEFERRED_RESEARCH)
    if repeated_backlog:
        research_secondary.append(CATEGORY_REPEATED_BACKLOG)

    proposal = build_track_proposal(
        track.metadata,
        usable,
        artist_rules=artist_rules,
        file_id=track.file_id,
        hdrr_policy=hdrr_policy,
    )
    stale_acoustic = _stale_acoustic_fields(db, track, all_candidates)
    entries: List[Dict[str, Any]] = []
    stats = {
        "usable_candidates": len(usable),
        "excluded_candidates": len(excluded),
        "protected_fields": 0,
        "already_in_sheet": 0,
        "accepted_fields": 0,
        "research_state": state,
        "research_reason": state_reason,
        "stale_acoustic_fields": sorted(stale_acoustic),
        "invalid_bpm_measurements": 0,
        "bpm_measurement_exclusions": [],
    }

    for field in fields:
        accepted_value = _field_value(field, proposal.get(field))
        level, why = field_decision(usable, field, proposal)
        if level not in ("HIGH", "MEDIUM") or not accepted_value:
            accepted_value = ""
        decision = manual.get(field) or {}
        local_value = _field_value(field, decision.get("value"))
        decision_state = str(decision.get("state") or "").upper()
        owned = str(decision.get("reason") or "").startswith(RECOVERY_REASON_PREFIX)
        if not decision:
            protected = False
        elif owned and decision_state in ("", ACCEPTED_STATE):
            # A row this module wrote is editable by a later recovery plan.
            protected = False
        elif decision_state in PROTECTED_STATES:
            protected = True
        elif decision_state in ("", ACCEPTED_STATE, "MEDIUM_PROVISIONAL", "RECOVERED"):
            # A previously derived decision is not human authority; better evidence may supersede it.
            protected = False
        else:
            protected = True
        sheet_value = _sheet_field(sheet or {}, field) if sheet_available else ""

        provenance = []
        if accepted_value:
            stats["accepted_fields"] += 1
            for value, family, _status in candidate_field_values(
                list(usable), field, parent_genre=_field_value("genre", proposal.get("genre"))
            ):
                if _field_value(field, value) == accepted_value:
                    provenance.append(str(family or ""))
        if protected and accepted_value and not _same_value(field, local_value, accepted_value):
            stats["protected_fields"] += 1
            entries.append(
                _entry(
                    track,
                    field,
                    CATEGORY_PROTECTED_MANUAL,
                    value=accepted_value,
                    level=level,
                    reason=why,
                    sheet_value=sheet_value,
                    local_value=local_value,
                    reusable=False,
                    provenance=provenance,
                    blocks=["protected_manual_value"],
                    detail="a protected manual/verified value is authoritative; cached evidence is not promoted",
                )
            )
            continue
        if protected:
            stats["protected_fields"] += 1
            continue
        if accepted_value:
            if sheet_available and _same_value(field, sheet_value, accepted_value):
                stats["already_in_sheet"] += 1
                continue
            secondary = list(research_secondary)
            if repeated_backlog:
                category = CATEGORY_REPEATED_BACKLOG
            elif not research_complete:
                category = CATEGORY_DEFERRED_RESEARCH
            elif local_value and not _same_value(field, local_value, accepted_value):
                category = CATEGORY_STALE_RESOLVER
                secondary.append("superseded_local_decision")
            else:
                category = CATEGORY_ACCEPTED_NOT_IN_SHEET
            entries.append(
                _entry(
                    track,
                    field,
                    category,
                    value=accepted_value,
                    level=level,
                    reason=why,
                    sheet_value=sheet_value,
                    local_value=local_value,
                    reusable=True,
                    provenance=provenance,
                    secondary=secondary,
                    detail=(
                        "accepted from stored evidence; no Sheet row read for this plan"
                        if not sheet_available
                        else "accepted from stored evidence and not yet present in the Sheet"
                    ),
                )
            )
            continue

        if sheet_available and sheet_value:
            entries.append(
                _entry(
                    track,
                    field,
                    CATEGORY_SHEET_VALUE_ABSENT_LOCALLY,
                    value=_field_value(field, sheet_value),
                    level="LOW",
                    reason="no usable local evidence for the Sheet value",
                    sheet_value=sheet_value,
                    local_value=local_value,
                    reusable=False,
                    blocks=["sheet_value_not_locally_supported"],
                    detail="the Sheet value is user/manual authority and is never adopted as machine evidence automatically",
                )
            )
            continue
        if field in stale_acoustic:
            entries.append(
                _entry(
                    track,
                    field,
                    CATEGORY_STALE_ACOUSTIC,
                    value="",
                    level="LOW",
                    reason=stale_acoustic[field],
                    reusable=False,
                    blocks=["stale_acoustic_analysis"],
                    detail="targeted reanalysis is required; stale acoustic evidence is never reused",
                )
            )
            continue
        values, corroborated, excluded = _disagreement_values(field, usable, proposal)
        if excluded:
            stats["invalid_bpm_measurements"] += len(excluded)
            stats["bpm_measurement_exclusions"].extend(
                {
                    "file_id": str(track.file_id),
                    "name": str(getattr(track, "name", "") or ""),
                    "field": field,
                    "reason": "malformed_bpm_measurement",
                    **item,
                }
                for item in excluded
            )
        if len(values) > 1 or corroborated or excluded:
            entry = _entry(
                track,
                field,
                CATEGORY_PROVIDER_DISAGREEMENT,
                value=corroborated or "",
                level="MEDIUM" if corroborated else "LOW",
                reason=why or "stored evidence disagrees",
                reusable=bool(corroborated),
                blocks=[] if corroborated else ["unresolved_provider_disagreement"],
                detail=(
                    "independently corroborated value recovered from stored evidence"
                    if corroborated
                    else "distinct recording-specific values remain unresolved; review required"
                ),
            )
            entry["excluded_measurements"] = len(excluded)
            if excluded:
                entry["blocks"] = sorted(set(entry["blocks"]) | {"malformed_bpm_measurement"})
                entry["detail"] += (
                    f"; {len(excluded)} stored measurement(s) had no usable numeric BPM and were excluded"
                )
            entries.append(entry)
            continue

    if not usable and not entries:
        entries.append(
            _entry(
                track,
                "*",
                CATEGORY_NO_USABLE_EVIDENCE,
                level="LOW",
                reason=state_reason,
                reusable=False,
                blocks=["no_usable_candidate_evidence"],
                detail=(
                    f"{len(all_candidates)} stored candidate(s) were excluded by policy/version/staleness"
                    if all_candidates
                    else "no candidate evidence is stored for this track"
                ),
            )
        )
    return entries, stats


def classify_evidence_reuse(
    db: Database,
    config: Any,
    *,
    scope: Any = "all",
    sheet_rows: Optional[Any] = None,
    fields: Optional[Iterable[str]] = None,
    now: Optional[datetime] = None,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
) -> Dict[str, Any]:
    """Classify stored evidence that is not yet usable/transferred. Read-only, no network.

    ``progress_callback(index, total, file_id)`` is an optional, purely observational hook for the
    shared live-progress reporter. It is called once per in-scope track with a 1-based index, the
    exact in-scope total and the track ID; a failing callback is ignored and never aborts the pass.
    """
    field_list = _normalise_fields(fields)
    canonical_scope = normalize_scope(scope)
    sheet = _sheet_snapshot(sheet_rows)
    sheet_available = bool(sheet_rows)
    scoped_ids = _scope_file_ids(db, canonical_scope)
    tracks = [
        t
        for t in db.get_all_tracks(live_only=False)
        if not t.quarantined and not t.content_stale and (scoped_ids is None or t.file_id in scoped_ids)
    ]
    manual = _existing_decisions(db, [t.file_id for t in tracks])
    artist_rules = load_artist_rules(db=db, config=config, active_only=True)
    hdrr_policy = hdrr_policy_from_config(config)
    disabled = _disabled_families(config)
    now_iso = _utc_iso(now)

    entries: List[Dict[str, Any]] = []
    track_stats: Dict[str, Dict[str, Any]] = {}
    errors: List[Dict[str, Any]] = []
    total_tracks = len(tracks)
    for position, track in enumerate(tracks, start=1):
        if progress_callback is not None:
            try:
                progress_callback(position, total_tracks, str(track.file_id))
            except Exception:
                pass
        try:
            track_entries, stats = _classify_track(
                db,
                config,
                track,
                fields=field_list,
                manual=manual.get(track.file_id, {}),
                sheet=sheet.get(track.file_id) if sheet_available else None,
                sheet_available=sheet_available and track.file_id in sheet,
                artist_rules=artist_rules,
                hdrr_policy=hdrr_policy,
                disabled=disabled,
                now_iso=now_iso,
            )
        except Exception as exc:
            # One corrupt/malformed stored record must not abort a whole-library preview. The
            # excluded track is named in the report and in the plan's ``errors``; nothing is written.
            errors.append(
                {
                    "file_id": str(track.file_id),
                    "name": str(getattr(track, "name", "") or ""),
                    "reason": "classification_error",
                    "error": f"{type(exc).__name__}: {exc}"[:300],
                }
            )
            track_entries = [
                _entry(
                    track,
                    "*",
                    CATEGORY_CLASSIFICATION_ERROR,
                    reason="classification_error",
                    reusable=False,
                    blocks=["classification_error_excluded"],
                    detail=(
                        "stored evidence for this track could not be evaluated; it is excluded from "
                        "the plan and no value is proposed for it"
                    ),
                )
            ]
            stats = {
                "usable_candidates": 0,
                "excluded_candidates": 0,
                "protected_fields": 0,
                "already_in_sheet": 0,
                "accepted_fields": 0,
                "research_state": "unknown",
                "research_reason": "classification_error",
                "stale_acoustic_fields": [],
                "invalid_bpm_measurements": 0,
                "bpm_measurement_exclusions": [],
            }
        entries.extend(track_entries)
        track_stats[track.file_id] = stats

    measurement_exclusions = [
        item
        for stats in track_stats.values()
        for item in stats.get("bpm_measurement_exclusions") or []
    ]

    entries.sort(key=lambda e: (e["file_id"], FIELD_ORDER.index(e["field"]) if e["field"] in FIELD_ORDER else 99))
    by_category: Dict[str, Dict[str, Any]] = {}
    for category in CATEGORIES:
        rows = [e for e in entries if e["category"] == category]
        by_category[category] = {
            "count": len(rows),
            "tracks": len({e["file_id"] for e in rows}),
            "reusable": sum(1 for e in rows if e["reusable"]),
            "by_field": dict(sorted(Counter(e["field"] for e in rows).items())),
        }
    field_summary = {}
    for field in field_list:
        rows = [e for e in entries if e["field"] == field]
        field_summary[field] = {
            "entries": len(rows),
            "reusable": sum(1 for e in rows if e["reusable"]),
            "usable_values": sum(1 for e in rows if e["cached_value"]),
            "categories": dict(sorted(Counter(e["category"] for e in rows).items())),
            "levels": dict(sorted(Counter(e["confidence"] for e in rows if e["cached_value"]).items())),
        }
    digest_payload = [
        {
            "file_id": e["file_id"],
            "field": e["field"],
            "category": e["category"],
            "value": e["cached_value"],
            "reusable": e["reusable"],
        }
        for e in entries
    ]
    return {
        "version": EVIDENCE_RECOVERY_VERSION,
        "mode": CLASSIFICATION_MODE,
        "generated_utc": _utc_iso(now),
        "scope": canonical_scope,
        "fields": list(field_list),
        "sheet_available": sheet_available,
        "read_only": True,
        "network_requests": 0,
        "db_mutations": 0,
        "tracks_evaluated": len(tracks),
        "entries": entries,
        "categories": by_category,
        "field_summary": field_summary,
        "counts": {
            "entries": len(entries),
            "reusable_entries": sum(1 for e in entries if e["reusable"]),
            "tracks_with_reusable_evidence": len({e["file_id"] for e in entries if e["reusable"]}),
            "protected_fields": sum(s["protected_fields"] for s in track_stats.values()),
            "already_in_sheet": sum(s["already_in_sheet"] for s in track_stats.values()),
            "accepted_fields_seen": sum(s["accepted_fields"] for s in track_stats.values()),
            "usable_candidates": sum(s["usable_candidates"] for s in track_stats.values()),
            "excluded_candidates": sum(s["excluded_candidates"] for s in track_stats.values()),
            "excluded_bpm_measurements": len(measurement_exclusions),
            "excluded_tracks": len(errors),
        },
        "research": dict(
            sorted(
                Counter(s["research_state"] for s in track_stats.values()).items()
            )
        ),
        "evidence_digest": _digest({"version": EVIDENCE_RECOVERY_VERSION, "entries": digest_payload}),
        "excluded_measurements": measurement_exclusions,
        "errors": errors,
        "limitations": [
            "Reads stored candidates, local-acoustic analyses, field decisions and optional Sheet rows only.",
            "A Sheet value without local evidence is reported, never adopted as machine evidence.",
            "A stale analyzer version is not reusable; it needs a targeted reanalysis.",
            "A stored BPM measurement without a usable numeric raw_bpm is reported as excluded, never coerced into a value.",
            "A track whose stored evidence cannot be evaluated is excluded from the plan and listed in errors; the rest of the library is still classified.",
        ],
    }


# ---------------------------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------------------------


def compute_recovery_plan_sha256(plan: Mapping[str, Any]) -> str:
    """Digest of exactly what an operator approves: scope, fields and every proposed value."""
    items = []
    for item in plan.get("items") or []:
        fields = item.get("fields") or {}
        items.append(
            {
                "file_id": str(item.get("file_id") or ""),
                "fields": {
                    name: {
                        "after": str((fields.get(name) or {}).get("after") or ""),
                        "confidence": str((fields.get(name) or {}).get("confidence") or ""),
                        "reason": str((fields.get(name) or {}).get("reason") or ""),
                    }
                    for name in sorted(fields)
                },
            }
        )
    payload = {
        "journal_version": JOURNAL_VERSION,
        "mode": str(plan.get("mode") or ""),
        "version": str(plan.get("version") or ""),
        "scope": str(plan.get("scope") or ""),
        "fields": list(plan.get("fields") or []),
        "items": sorted(items, key=lambda entry: entry["file_id"]),
    }
    return _digest(payload)


def build_recovery_plan(
    db: Database,
    config: Any,
    *,
    scope: Any = "all",
    fields: Optional[Iterable[str]] = None,
    sheet_rows: Optional[Any] = None,
    now: Optional[datetime] = None,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
) -> Dict[str, Any]:
    """Build the read-only, digest-bound recovery plan (no writes, no network)."""
    classification = classify_evidence_reuse(
        db,
        config,
        scope=scope,
        sheet_rows=sheet_rows,
        fields=fields,
        now=now,
        progress_callback=progress_callback,
    )
    field_list = list(classification["fields"])
    grouped: Dict[str, Dict[str, Any]] = {}
    holds: List[Dict[str, Any]] = []
    proposals: List[Dict[str, Any]] = []
    for entry in classification["entries"]:
        if not entry["reusable"]:
            holds.append(
                {
                    "file_id": entry["file_id"],
                    "name": entry["name"],
                    "field": entry["field"],
                    "category": entry["category"],
                    "reason": entry["reason"],
                    "detail": entry["detail"],
                    "blocks": entry["blocks"],
                }
            )
            continue
        item = grouped.setdefault(
            entry["file_id"],
            {"file_id": entry["file_id"], "name": entry["name"], "fields": {}, "sheet_proposals": []},
        )
        item["fields"][entry["field"]] = {
            "before": entry["local_value"],
            "after": entry["cached_value"],
            "confidence": entry["confidence"],
            "reason": entry["reason"],
            "provenance": list(entry["provenance"]),
            "category": entry["category"],
            "sheet_before": entry["sheet_value"],
            "action": "recover_local",
        }
        proposals.append(
            {
                "file_id": entry["file_id"],
                "field": entry["field"],
                "before": entry["sheet_value"],
                "after": entry["cached_value"],
                "confidence": entry["confidence"],
                "provenance": list(entry["provenance"]),
            }
        )
    items = [grouped[fid] for fid in sorted(grouped)]
    projected: Counter = Counter()
    projected_new: Counter = Counter()
    for item in items:
        for name, change in item["fields"].items():
            projected[name] += 1
            if not change["before"] or not _same_value(name, change["before"], change["after"]):
                projected_new[name] += 1
    plan: Dict[str, Any] = {
        "version": EVIDENCE_RECOVERY_VERSION,
        "mode": PLAN_MODE,
        "journal_version": JOURNAL_VERSION,
        "generated_utc": _utc_iso(now),
        "scope": classification["scope"],
        "fields": field_list,
        "read_only": True,
        "network_requests": 0,
        "db_mutations": 0,
        "sheet_available": classification["sheet_available"],
        "items": items,
        "holds": holds,
        "sheet_proposals": proposals,
        "excluded_measurements": classification["excluded_measurements"],
        "errors": classification["errors"],
        "counts": {
            "tracks_evaluated": classification["tracks_evaluated"],
            "tracks_with_recovery": len(items),
            "recoverable_fields": sum(projected.values()),
            "holds": len(holds),
            "sheet_proposals": len(proposals),
            "excluded_bpm_measurements": classification["counts"]["excluded_bpm_measurements"],
            "excluded_tracks": classification["counts"]["excluded_tracks"],
        },
        "projected_recovered_fields": {f: int(projected.get(f, 0)) for f in field_list},
        "projected_newly_usable_fields": {f: int(projected_new.get(f, 0)) for f in field_list},
        "classification": {
            "evidence_digest": classification["evidence_digest"],
            "categories": {
                name: data
                for name, data in classification["categories"].items()
                if data["count"]
            },
        },
        "safety": {
            "provider_requests": 0,
            "sheet_writes": 0,
            "drive_writes": 0,
            "cache_deleted": False,
            "research_status_reset": False,
            "protected_values_rewritten": False,
            "values_invented": False,
            "requires": "an explicit approval of plan_sha256 and an apply run",
        },
        "limitations": list(classification["limitations"])
        + [
            "Sheet proposals are exported for the master Sheet workflow; this plan never writes them.",
        ],
    }
    plan["plan_sha256"] = compute_recovery_plan_sha256(plan)
    return plan


# ---------------------------------------------------------------------------------------------
# Apply (local metadata only)
# ---------------------------------------------------------------------------------------------


def _write_journal(
    db: Database,
    manifest_id: str,
    journal: Dict[str, Any],
    journal_path: Optional[Path],
) -> None:
    db.save_rollback_manifest(manifest_id, str(journal.get("status") or "planned"), journal)
    if journal_path is not None:
        journal_path.parent.mkdir(parents=True, exist_ok=True)
        journal_path.write_text(json.dumps(journal, indent=2, ensure_ascii=False), encoding="utf-8")


def _merge_counts(target: Counter, source: Mapping[str, Any]) -> None:
    for key, value in (source or {}).items():
        try:
            target[str(key)] += int(value or 0)
        except (TypeError, ValueError):
            continue


def apply_recovery_plan(
    db: Database,
    config: Any,
    plan: Mapping[str, Any],
    confirm_sha256: str,
    *,
    journal_path: Optional[Path] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Apply an approved recovery plan to the local metadata authority only.

    Values are written to ``field_decisions`` (state ``ACCEPTED``) because that is the durable local
    metadata authority read by coverage, routing and the Sheet preview. ``tracks`` tag/identity
    columns are deliberately untouched: rewriting ``embedded_bpm``/``embedded_key`` would
    misrepresent an embedded tag as first-party evidence. No Sheet, Drive, provider or research
    status is touched.
    """
    if not isinstance(plan, Mapping):
        raise RuntimeError("Refusing evidence recovery: the plan must be a parsed JSON object.")
    if str(plan.get("mode") or "") != PLAN_MODE:
        raise RuntimeError("Refusing evidence recovery: plan mode is not metadata_evidence_recovery_plan.")
    if str(plan.get("version") or "") != EVIDENCE_RECOVERY_VERSION:
        raise RuntimeError("Refusing evidence recovery: plan was built by a different release.")
    expected = str(plan.get("plan_sha256") or "").strip()
    given = str(confirm_sha256 or "").strip()
    if not expected or given != expected or compute_recovery_plan_sha256(plan) != expected:
        raise RuntimeError(
            "Refusing evidence recovery: --confirm-sha256 does not match the approved plan digest."
        )
    if plan.get("read_only") is not True:
        raise RuntimeError("Refusing evidence recovery: a plan must declare read_only=True.")
    items = list(plan.get("items") or [])
    for item in items:
        fid = str(item.get("file_id") or "")
        if not fid:
            raise RuntimeError("Refusing evidence recovery: a plan item has no file_id.")
        for name, change in (item.get("fields") or {}).items():
            if name not in FIELD_ORDER or not str(change.get("after") or "").strip():
                raise RuntimeError(
                    f"Refusing evidence recovery: invalid field entry {name!r} for {fid}."
                )
    if not items:
        return {
            "manifest_id": "",
            "status": "noop_empty_plan",
            "recovered_by_field": {},
            "previously_unavailable_now_usable": {},
            "already_applied": 0,
        }

    manifest_id = f"{JOURNAL_KIND}_{expected[:12]}"
    existing = db.get_rollback_manifest(manifest_id) or {}
    if existing and str(existing.get("kind") or "") != JOURNAL_KIND:
        raise RuntimeError(
            f"Refusing evidence recovery: manifest id collision with kind '{existing.get('kind')}'."
        )
    if existing and str(existing.get("plan_sha256") or "") not in ("", expected):
        raise RuntimeError("Refusing evidence recovery: journal belongs to a different plan.")
    prior_status = str(existing.get("status") or "")
    prior_new: Counter = Counter()
    _merge_counts(prior_new, existing.get("previously_unavailable_now_usable") or {})
    if prior_status in ("applied", "noop") and existing:
        # Duplicate execution is a no-op: never rewrite values already journaled as applied.
        return {
            "manifest_id": manifest_id,
            "status": "already_applied",
            "plan_sha256": expected,
            "recovered_by_field": dict(existing.get("recovered_by_field") or {}),
            "previously_unavailable_now_usable": dict(prior_new),
            "already_applied": len(existing.get("items") or {}),
            "counts": dict(existing.get("counts") or {}),
        }

    now_ts = _utc_iso(now)
    journal: Dict[str, Any] = {
        "manifest_id": manifest_id,
        "kind": JOURNAL_KIND,
        "version": EVIDENCE_RECOVERY_VERSION,
        "mode": PLAN_MODE,
        "journal_version": JOURNAL_VERSION,
        "plan_sha256": expected,
        "scope": str(plan.get("scope") or ""),
        "fields": list(plan.get("fields") or []),
        "created_utc": existing.get("created_utc") or now_ts,
        "updated_utc": now_ts,
        "status": "in_progress",
        "items": dict(existing.get("items") or {}),
        "recovered_by_field": dict(existing.get("recovered_by_field") or {}),
    }
    _write_journal(db, manifest_id, journal, journal_path)

    recovered: Counter = Counter()
    _merge_counts(recovered, journal.get("recovered_by_field") or {})
    already = 0
    conflicts: List[Dict[str, Any]] = []
    for item in items:
        fid = str(item["file_id"])
        prior = journal["items"].get(fid) or {}
        if prior.get("state") == "applied":
            already += 1
            continue
        record: Dict[str, Any] = {
            "file_id": fid,
            "name": str(item.get("name") or ""),
            "state": "in_progress",
            "fields": {},
        }
        journal["items"][fid] = record
        _write_journal(db, manifest_id, journal, journal_path)

        written: Dict[str, Any] = {}
        blocked: List[Dict[str, str]] = []
        try:
            with db._get_connection() as conn:
                for name, change in (item.get("fields") or {}).items():
                    value = str(change.get("after") or "").strip()
                    level = str(change.get("confidence") or "MEDIUM").upper()
                    if level not in ("HIGH", "MEDIUM"):
                        level = "MEDIUM"
                    lock = conn.execute(
                        "SELECT value FROM manual_field_locks WHERE file_id = ? AND field_name = ?",
                        (fid, name),
                    ).fetchone()
                    if lock is not None:
                        blocked.append(
                            {
                                "field": name,
                                "reason": "durable_manual_field_lock",
                                "state": "USER_LOCKED",
                            }
                        )
                        continue
                    row = conn.execute(
                        "SELECT state, value, reason FROM field_decisions WHERE file_id = ? AND field_name = ?",
                        (fid, name),
                    ).fetchone()
                    if row is not None:
                        state = str(row["state"] or "").upper()
                        owned = str(row["reason"] or "").startswith(RECOVERY_REASON_PREFIX)
                        if state in PROTECTED_STATES and not owned:
                            blocked.append(
                                {
                                    "field": name,
                                    "reason": "protected_manual_value",
                                    "state": state,
                                }
                            )
                            continue
                    conn.execute(
                        "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(file_id, field_name) DO UPDATE SET "
                        "value=excluded.value, level=excluded.level, state=excluded.state, "
                        "reason=excluded.reason, updated_utc=excluded.updated_utc",
                        (
                            fid,
                            name,
                            value,
                            level,
                            ACCEPTED_STATE,
                            f"{RECOVERY_REASON_PREFIX}{str(change.get('category') or 'accepted')}"[:300],
                            now_ts,
                        ),
                    )
                    written[name] = {
                        "value": value,
                        "level": level,
                        "category": str(change.get("category") or ""),
                        "provenance": list(change.get("provenance") or []),
                    }
                    recovered[name] += 1
                    if not str(change.get("before") or "") or not _same_value(name, change.get("before"), value):
                        prior_new[name] += 1
        except Exception as exc:  # a local write failure must be journaled, not hidden
            record["state"] = "failed"
            record["error"] = str(exc)[:500]
            if written:
                record["fields"] = written
            journal["status"] = "partial"
            journal["updated_utc"] = _utc_iso(now)
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        record["fields"] = written
        record["blocked"] = blocked
        record["state"] = "applied" if written else "skipped"
        record["applied_utc"] = _utc_iso(now)
        if blocked:
            conflicts.extend({"file_id": fid, **entry} for entry in blocked)
        _write_journal(db, manifest_id, journal, journal_path)

    applied_items = sum(1 for rec in journal["items"].values() if rec.get("state") == "applied")
    skipped = sum(1 for rec in journal["items"].values() if rec.get("state") in ("skipped", "failed"))
    if applied_items and skipped:
        status = "partial"
    elif applied_items:
        status = "applied"
    elif skipped:
        status = "failed"
    else:
        status = "noop"
    journal["status"] = status
    journal["recovered_by_field"] = {f: int(recovered.get(f, 0)) for f in FIELD_ORDER if recovered.get(f)}
    journal["previously_unavailable_now_usable"] = {
        f: int(prior_new.get(f, 0)) for f in FIELD_ORDER if prior_new.get(f)
    }
    journal["counts"] = {
        "items": len(items),
        "applied_items": applied_items,
        "already_applied": already,
        "skipped_or_failed": skipped,
        "recovered_fields": sum(recovered.values()),
        "protected_blocked": len(conflicts),
    }
    journal["updated_utc"] = _utc_iso(now)
    _write_journal(db, manifest_id, journal, journal_path)
    return {
        "manifest_id": manifest_id,
        "status": status,
        "plan_sha256": expected,
        "recovered_by_field": dict(journal["recovered_by_field"]),
        "previously_unavailable_now_usable": dict(journal["previously_unavailable_now_usable"]),
        "already_applied": already,
        "blocked_protected": conflicts,
        "counts": dict(journal["counts"]),
        "items": [
            journal["items"][str(item["file_id"])]
            for item in items
            if str(item["file_id"]) in journal["items"]
        ],
    }


def recovery_summary(result: Mapping[str, Any]) -> Dict[str, Any]:
    """Machine-readable summary with the exact numbers a release report needs."""
    recovered = {str(k): int(v or 0) for k, v in (result.get("recovered_by_field") or {}).items()}
    newly = {
        str(k): int(v or 0) for k, v in (result.get("previously_unavailable_now_usable") or {}).items()
    }
    counts = dict(result.get("counts") or {})
    return {
        "version": EVIDENCE_RECOVERY_VERSION,
        "manifest_id": str(result.get("manifest_id") or ""),
        "status": str(result.get("status") or ""),
        "recovered_fields_total": sum(recovered.values()),
        "recovered_by_field": recovered,
        "previously_unavailable_now_usable": newly,
        "previously_unavailable_now_usable_total": sum(newly.values()),
        "already_applied": int(result.get("already_applied") or 0),
        "protected_blocked": len(result.get("blocked_protected") or []),
        "counts": counts,
        "note": (
            "Only fields accepted from stored evidence are counted. Recovery never changes Sheet "
            "values, Drive parents, research status or cached candidates."
        ),
    }


def get_recovered_metadata(db: Database, file_id: str) -> Dict[str, Dict[str, Any]]:
    """Read back the local metadata authority written by recovery (for diagnostics/tests)."""
    rows = _existing_decisions(db, [str(file_id)]).get(str(file_id), {})
    return {
        field: dict(record)
        for field, record in rows.items()
        if str(record.get("reason") or "").startswith(RECOVERY_REASON_PREFIX)
    }
