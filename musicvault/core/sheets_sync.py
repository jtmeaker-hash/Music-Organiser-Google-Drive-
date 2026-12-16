"""
Controlled Google Sheets Write Preview, Approval-Gated `Tracks` Execution,
`Artist_Rules` Tab Synchronization, and Deterministic Rollback.

Safety Invariants:
1. Physical Google Drive operations (moves, renames, deletions, folder creation) are NEVER touched
   or enabled here — forced dry-run protection holds unconditionally.
2. Only validated `HIGH` and `MEDIUM` confidence metadata may populate `Tracks` (`Genre`, `Subgenre`,
   `BPM`, `Key`). `LOW` confidence results, artist-derived uncorroborated tags, `TERMS_HOLD` items,
   and unresolved conflicts remain strictly in the review pipeline.
3. Manually verified / locked fields (`USER_LOCKED`, `HIGH_LOCKED`, `MOVED`/`ANALYSED`, verified `M`/`P`
   notes, `REVIEW_HOLD`) and concrete existing metadata values are strictly protected; lower-quality
   or contradictory evidence NEVER overwrites existing data.
4. Live `Tracks` updates require an explicit `preview_sha256` confirmation matching the generated
   before-and-after preview AND optimistic pre-flight verification that target rows have not drifted.
5. Every controlled write records a 0600 JSON pre-write backup + SQLite `rollback_manifests` entry
   and uses `valueInputOption="RAW"` so spreadsheet formulas can never execute.
"""
import hashlib
import json
import math
import os
import re
import stat
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ..cli.formatting import sanitize_csv_cell
from ..config import Config
from ..db import Database
from ..models import Candidate, Track
from ..providers.base import canonical_provider_family
from ..services.sheets import (
    ARTIST_RULES_HEADERS,
    ARTIST_RULES_TAB_NAME,
    VerifiedSheetIndex,
    _col_letter,
)
from .acoustic import ACOUSTIC_ANALYZER_VERSION
from .acoustic_retirement import (
    HOLD_ACOUSTIC_RETIRED,
    HOLD_UNKNOWN_PROVENANCE,
    candidate_provenance_status,
    classify_durable_decision,
    classify_provenance,
    describe_retirement,
    is_acoustic_evidence_token,
)
from .artist_rules import ArtistRule, artist_rule_to_sheet_row, load_artist_rules
from .field_contract import (
    CATEGORY_CONFIDENCE_UPGRADE,
    CATEGORY_CORRECTION,
    CATEGORY_EXISTING_TRANSFERRED,
    CATEGORY_NEWLY_RESOLVED,
    FIELD_CONTRACT_VERSION,
    HOLD_AUTHORITY_LOOKUP_FAILED,
    HOLD_CODES,
    HOLD_TEMPO_CONFLICT,
    OUTCOME_WRITE,
    evaluate_change,
    evaluate_stored_candidate_conflicts,
    is_placeholder,
    load_field_authority,
    provenance_class,
    values_agree,
)
from .licensing import resolve_cleared_families
from .provider_policy import _families
from .rules import (
    COL,
    EXTRA_HEADERS,
    FIELDS,
    STATE_COL,
    build_track_proposal,
    candidate_field_values,
    format_display_bpm,
    hdrr_policy_from_config,
    evaluate_cleared_field_sufficiency,
    field_decision,
    parse_lock_states,
    planned_row,
    usable_authority_decisions,
)


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# A live Tracks write is bounded to a reviewed pilot subset, never a whole-sheet rewrite.
PILOT_MAX_ROW_UPDATES = 25
# A reviewed batch may be smaller, but never unbounded. Larger libraries are advanced in consecutive
# approved batches; the remainder is reported as deferred rather than silently dropped.
SHEETS_BATCH_HARD_CAP = 50

# Durable apply/rollback lifecycle states. A content digest identifies the approved writes; an
# approval id identifies one generation of that preview, so a consumed approval cannot be replayed
# while a fresh approval may legitimately re-apply identical content after a verified rollback.
APPLY_MARKER_KIND = "sheets_tracks_apply_marker"
APPLY_MARKER_PREFIX = "sheets_apply_"

APPLY_STATE_IN_PROGRESS = "in_progress"
APPLY_STATE_APPLIED = "applied"
APPLY_STATE_ROLLBACK_IN_PROGRESS = "rollback_in_progress"
APPLY_STATE_ROLLED_BACK = "rolled_back"
APPLY_STATE_ROLLED_BACK_UNVERIFIED = "rolled_back_unverified"
APPLY_STATE_ROLLBACK_PARTIAL = "rollback_partial"
APPLY_STATE_ROLLBACK_FAILED = "rollback_failed"

METADATA_ONLY_FIELDS = frozenset({"bpm", "key", "genre", "subgenre"})


class PreWriteRefusalError(RuntimeError):
    """Raised when a live Sheet write is refused strictly BEFORE any remote mutation or in_progress intent."""

_APPLY_HISTORY_LIMIT = 20


def _acoustic_evidence_is_current(candidate: Candidate, field_name: str = "") -> bool:
    """Whole-row (or one field's) local-acoustic analyzer compatibility.

    Kept as the canonical predicate for callers that need a yes/no answer; the write builder uses
    the field-scoped form so a stale key does not discard a still-valid BPM.
    """
    if canonical_provider_family(candidate.source_family or candidate.provider) != "local_acoustic":
        return True
    from .acoustic_evidence import candidate_field_compatibility

    compat = candidate_field_compatibility(candidate.source_metadata or {})
    if field_name:
        return bool(compat.get(field_name))
    return bool(compat["bpm"] and compat["key"])


def _acoustic_candidates_for_write(
    candidates: Sequence[Candidate],
) -> Tuple[List[Candidate], int, int]:
    """Return write-eligible candidates with field-specific analyzer compatibility.

    v2.2.0 changed only the key algorithm, so a 2.0.7 measurement's BPM is still valid evidence.
    Instead of dropping the whole local-acoustic candidate (which would discard a trustworthy BPM),
    the key is removed from a stale candidate and only the BPM survives. A candidate that can supply
    neither field at its analyzer version is excluded entirely. Catalogue candidates are untouched.

    Returns ``(kept, dropped, bpm_only)``.
    """
    from dataclasses import replace

    from .acoustic_evidence import candidate_field_compatibility

    kept: List[Candidate] = []
    dropped = 0
    bpm_only = 0
    for candidate in candidates:
        if canonical_provider_family(candidate.source_family or candidate.provider) != "local_acoustic":
            kept.append(candidate)
            continue
        metadata = candidate.source_metadata or {}
        compat = candidate_field_compatibility(metadata)
        if compat["bpm"] and compat["key"]:
            kept.append(candidate)
            continue
        if compat["bpm"] and candidate.bpm is not None:
            scoped_meta = dict(metadata)
            scoped_meta["key_dropped_reason"] = (
                "analyzer_version_stale_for_key:"
                f"{scoped_meta.get('analyzer_version') or 'missing'}->2.2.0"
            )
            scoped_meta["key_confidence"] = ""
            kept.append(replace(candidate, key=None, source_metadata=scoped_meta))
            bpm_only += 1
            continue
        dropped += 1
    return kept, dropped, bpm_only


def _outcome_bucket_for_decision(decision: str) -> str:
    """Map a per-field decision code to the operator-facing reason a field was not proposed."""
    code = str(decision or "").upper()
    if code == "LOCKED":
        return "locked_in_sheet"
    if code == "REVIEW_HOLD":
        return "human_review_hold"
    if code == "TERMS_HOLD":
        return "provider_terms_not_cleared"
    if code == "PAIR_INCOMPATIBLE_HOLD":
        return "incompatible_genre_subgenre_pair"
    if code == "EXISTING_CONFLICT_REVIEW":
        return "existing_sheet_value_disagrees"
    if code == "REVIEW":
        return "low_confidence_or_unresolved"
    if code == "SCOPED_FIELD_EXCLUDED":
        return "outside_field_selection"
    if code == "LOCK_ERROR_HOLD":
        return "malformed_lock_cells"
    if code in ("EXISTING_UNVERIFIED", "MEDIUM_PROVISIONAL", "HIGH_LOCKED"):
        return "sheet_populated"
    return "no_usable_evidence"


def _disabled_provider_families(config: Config) -> Set[str]:
    raw = (config.get("DISABLED_RESEARCH_PROVIDERS", "") or "").strip()
    out = set(_families(raw.split(","), allow_wikidata=True)) if raw else set()
    if not config.get_bool("HDRR_ENABLED", True):
        out.add("hdrr")
    return out


def _compute_preview_sha256(
    spreadsheet_id: str,
    row_updates: List[Dict[str, Any]],
    header_writes: Optional[List[Dict[str, Any]]] = None,
    scope: Optional[Dict[str, Any]] = None,
) -> str:
    canonical_items = [
        {
            "row_num": item["row_num"],
            "file_id": item["file_id"],
            "cell_writes": item["cell_writes"],
        }
        for item in sorted(row_updates, key=lambda x: int(x["row_num"]))
    ]
    canonical_headers = [
        {"range": hw["range"], "before": hw["before"], "after": hw["after"]}
        for hw in sorted(header_writes or [], key=lambda x: int(x["col_index_0"]))
    ]
    payload: Dict[str, Any] = {
        "spreadsheet_id": spreadsheet_id,
        "headers": canonical_headers,
        "updates": canonical_items,
    }
    # A scoped preview binds its selection and field scope into the digest, so an approved one-file
    # plan can never be executed as a wider plan (or with a different field scope). Unscoped legacy
    # previews omit the key and keep their historical digest.
    if scope is not None:
        payload["scope"] = scope
    blob = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _preview_scope(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Canonical execution scope carried by a preview (kept absent for pre-v2.0.7.1 previews)."""
    if (
        payload.get("selected_file_ids") is None
        and payload.get("pilot_fields") is None
        and "catalogue_only" not in payload
    ):
        return None
    scope: Dict[str, Any] = {
        "selected_file_ids": sorted(str(x) for x in (payload.get("selected_file_ids") or [])),
        "fields": sorted(str(x) for x in (payload.get("pilot_fields") or [])),
        "catalogue_only": bool(payload.get("catalogue_only")),
    }
    if payload.get("fill_only"):
        scope["fill_only"] = True
    return scope


def _field_provenance_sources(
    track: Track,
    candidates: List[Candidate],
    field: str,
    proposal: Dict[str, Any],
) -> List[str]:
    override_fields = set(proposal.get("artist_rule_override_fields") or [])
    if field in override_fields:
        return ["artist_rule"]
    parent_g = str(proposal.get("genre", "") or "")
    matched = candidate_field_values(
        candidates,
        field,
        parent_genre=parent_g if field == "subgenre" else "",
        query_meta=proposal.get("_query_meta"),
    )
    fams = sorted({x[1] for x in matched if x[1]})
    if fams:
        if field == "subgenre" and any(
            canonical_provider_family(c.source_family or c.provider) == "hdrr"
            and any(g == proposal.get("subgenre") for g in (c.genre or []))
            for c in candidates
        ):
            fams = sorted(set(fams) | {"hdrr_corroborated"})
        return [fam for fam in fams if not is_acoustic_evidence_token(fam)]
    if field == "bpm" and track.metadata.embedded_bpm:
        return ["embedded"]
    if field == "key" and track.metadata.embedded_key:
        return ["embedded"]
    return []


_PROVENANCE_FAMILIES = (
    "audiometa",
    "musicbrainz",
    "discogs",
    "sonovault",
    "getsongbpm",
    "getsongkey",
    "hdrr",
    "beatport",
    "embedded",
    "artist_rule",
    "manual",
)


def _apply_durable_proposal(
    proposal: Mapping[str, Any], decisions: Mapping[str, Mapping[str, Any]]
) -> Tuple[Dict[str, Any], Dict[str, str]]:
    """Fill a proposal field from a usable durable decision when the resolver has no value.

    A resolved key that has no fresh candidate used to reach the planner as an empty value, so the
    Sheet key review state said "missing evidence" while the database already held a decision. Only
    an empty or placeholder proposal is filled; a live conflict is never overwritten.
    """
    out = dict(proposal)
    applied: Dict[str, str] = {}
    for field, entry in (decisions or {}).items():
        value = str(entry.get("value") or "").strip()
        if not value:
            continue
        current = out.get(field)
        if field == "bpm":
            current_text = "" if current is None else format_display_bpm(current)
        else:
            current_text = str(current or "").strip()
        if current_text and current_text.upper() != "CONFLICT" and not is_placeholder(field, current_text):
            continue
        if field == "bpm":
            try:
                out["bpm"] = int(round(float(value)))
            except (TypeError, ValueError):
                continue
            out["bpm_display"] = format_display_bpm(out["bpm"])
        else:
            out[field] = value
        applied[field] = value
    return out, applied


def _authority_provenance(entry: Optional[Mapping[str, Any]]) -> List[str]:
    """Provenance for a durable transfer: the decision plus the families named in its reason.

    Acoustic families are never returned. If the reason names only acoustic or unknown provenance,
    only the persistence label is returned, so the retirement gate holds the field.
    """
    reason = str((entry or {}).get("reason") or "")
    reason_low = reason.casefold()
    families = [family for family in _PROVENANCE_FAMILIES if family in reason_low]
    if "manual" in reason_low or "user" in reason_low:
        families.append("manual")
    info = classify_durable_decision(entry)
    if info.get("hold") and not info.get("manual_authority"):
        return ["durable_decision"]
    return ["durable_decision", *[f for f in families if not is_acoustic_evidence_token(f)]]


def normalize_bpm_write_value(value: Any) -> Tuple[int, str]:
    """Normalize and validate an integer BPM value at the Sheet producer boundary.

    Uses the existing integer rounding policy (``int(round(float(value)))``) while strictly
    refusing booleans, non-finite floats, non-numeric text, empty values, or out-of-range BPMs.
    """
    if value is None or isinstance(value, bool):
        raise ValueError(f"Invalid BPM payload: {value!r}")
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("Empty BPM payload")
        try:
            fval = float(text)
        except ValueError as exc:
            raise ValueError(f"Non-numeric BPM payload: {value!r}") from exc
    elif isinstance(value, (int, float)):
        fval = float(value)
    else:
        raise ValueError(f"Unsupported BPM payload type: {type(value).__name__}")
    if not math.isfinite(fval):
        raise ValueError(f"Non-finite BPM payload: {value!r}")
    ival = int(round(fval))
    if not (40 <= ival <= 350):
        raise ValueError(f"Out-of-range BPM payload: {value!r} -> {ival}")
    return ival, str(ival)


def build_tracks_write_preview(
    db: Database,
    config: Config,
    sheet_index: VerifiedSheetIndex,
    artist_rules: Optional[Iterable[ArtistRule]] = None,
    raw_rows_by_num: Optional[Dict[int, List[str]]] = None,
    max_row_updates: int = PILOT_MAX_ROW_UPDATES,
    file_ids: Optional[Iterable[str]] = None,
    writable_fields: Optional[Iterable[str]] = None,
    catalogue_only: bool = False,
    master_preview: bool = False,
    progress: Optional[Any] = None,
    raw_cell_types_by_range: Optional[Mapping[str, Mapping[str, Any]]] = None,
    protected_ranges: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Generate a complete, non-destructive before-and-after write preview for `Tracks` and `Artist_Rules`.
    Performs ZERO cloud writes.

    `file_ids` scopes the plan to exact full Drive IDs *before* the row cap; an empty/missing/ambiguous
    selection fails closed and can never fall back to every row. `writable_fields` bounds which core
    fields a pilot may write, and `catalogue_only` removes acoustic evidence from consideration entirely
    so a catalogue pilot is independent of the unvalidated acoustic acceptance gate.
    """
    selected_ids: Optional[List[str]] = None
    if file_ids is not None:
        selected_ids = [str(x).strip() for x in file_ids]
        if not selected_ids or any(not x for x in selected_ids):
            raise ValueError("A --file-id selection must contain at least one non-empty full Drive file ID.")
        if len(set(selected_ids)) != len(selected_ids):
            raise ValueError("A --file-id selection must not contain duplicate Drive file IDs.")
    if writable_fields is None:
        field_list = list(FIELDS)
    else:
        field_list = [str(f).strip().lower() for f in writable_fields if str(f).strip()]
        unknown = [f for f in field_list if f not in FIELDS]
        if not field_list or unknown:
            raise ValueError(f"Unsupported pilot field(s): {unknown or 'none'}; expected a subset of {FIELDS}.")
    writable_set = set(field_list)
    active_rules = (
        [r for r in artist_rules if r.is_active]
        if artist_rules is not None
        else load_artist_rules(db=db, config=config, active_only=True)
    )
    all_configured_rules = (
        list(artist_rules)
        if artist_rules is not None
        else load_artist_rules(db=db, config=config, active_only=False)
    )
    disabled = _disabled_provider_families(config)
    save_medium = config.save_medium
    terms_cleared = config.provider_terms_cleared
    with db._get_connection() as _lic_conn:
        cleared_fams, licensing_audit = resolve_cleared_families(config, conn=_lic_conn)

    if not sheet_index.schema_valid:
        return {
            "schema_valid": False,
            "schema_error": sheet_index.schema_error,
            "spreadsheet_id": config.sheet_id,
            "generated_utc": _utc_iso(),
            "approval_id": uuid.uuid4().hex,
            "approval_created_utc": _utc_iso(),
            "forced_drive_dry_run": True,
            "selected_file_ids": selected_ids,
            "pilot_fields": field_list,
            "catalogue_only": bool(catalogue_only),
            "preview_sha256": _compute_preview_sha256(
                config.sheet_id,
                [],
                scope=_preview_scope(
                    {"selected_file_ids": selected_ids, "pilot_fields": field_list, "catalogue_only": catalogue_only}
                ),
            ),
            "summary": {"eligible_row_updates": 0, "eligible_cell_writes": 0},
            "proposed_row_updates": [],
            "terms_held_candidates": [],
            "discrepancies_held_for_review": [],
            "low_or_conflict_held_sample": [],
            "artist_rules_preview": [artist_rule_to_sheet_row(r) for r in all_configured_rules if r.approval_status == "approved"],
        }

    # Map canonical field indices -> physical 0-based sheet column indices
    phys_col_map: Dict[str, int] = {
        f_name: sheet_index.columns.get(canon_idx, canon_idx)
        for f_name, canon_idx in COL.items()
    }
    phys_drive_col = sheet_index.drive_id_col

    # Check whether review columns Q:AA (indices 16..26) are safe to populate on updated rows
    padded_headers = sheet_index.headers + [""] * max(0, 27 - len(sheet_index.headers))
    review_cols_compatible = not any(
        padded_headers[16 + off] and padded_headers[16 + off] != expected
        for off, expected in enumerate(EXTRA_HEADERS)
    )
    review_headers_missing = review_cols_compatible and not all(
        padded_headers[16 + off] == expected for off, expected in enumerate(EXTRA_HEADERS)
    )

    tracks_by_id = {t.file_id: t for t in db.get_all_tracks(live_only=False)}
    indexed_known_ids = [fid for fid in sheet_index.unique_rows_by_id if fid in tracks_by_id]
    # One read-only load of durable authority for the whole sheet. A resolved value, a manual lock or
    # an unresolved conflict must decide a field before new evidence can propose a write (v2.2.3.1).
    authority = load_field_authority(db, indexed_known_ids)
    # v2.2.4: a failed authority lookup fails closed. It is never read as "no locks, no conflicts".
    authority_ok = bool(authority.get("complete", True))
    # One read-only load of dedicated key recovery states so key-recovery conflicts can never
    # become ordinary provisional Sheet writes even when a stale provisional field_decision exists.
    key_states_by_id: Dict[str, Any] = {}
    if indexed_known_ids:
        try:
            from .key_recovery import collect_key_states

            key_states_by_id = {
                ks.file_id: ks
                for ks in collect_key_states(config, db, scope="all", file_ids=indexed_known_ids)
            }
        except Exception:  # noqa: BLE001 - key recovery is additive conflict defense
            key_states_by_id = {}

    selected_set = set(selected_ids) if selected_ids is not None else None
    selection_missing: List[str] = []
    selection_ambiguous: List[str] = []
    matched_ids: List[str] = []
    selection_no_change: List[str] = []
    selection_not_in_inventory: List[str] = []
    selection_held: List[str] = []
    if selected_set is not None:
        ambiguous_requested = [fid for fid in selected_ids or [] if fid in sheet_index.duplicate_ids]
        if ambiguous_requested:
            raise ValueError(
                "Refusing scoped Sheets preview: requested Drive ID(s) appear in more than one Tracks row: "
                + ", ".join(ambiguous_requested)
            )
        sheet_ids = set(sheet_index.unique_rows_by_id)
        selection_missing = [fid for fid in selected_ids or [] if fid not in sheet_ids]
        matched_ids = [fid for fid in selected_ids or [] if fid in sheet_ids]
        if not matched_ids:
            raise ValueError(
                "Refusing scoped Sheets preview: none of the requested Drive IDs exist in the indexed Tracks sheet. "
                "No rows were selected."
            )

    proposed_row_updates: List[Dict[str, Any]] = []
    terms_held_candidates: List[Dict[str, Any]] = []
    discrepancies_held: List[Dict[str, Any]] = []
    low_or_conflict_held: List[Dict[str, Any]] = []

    counts = {
        "total_indexed_unique_rows": len(sheet_index.unique_rows_by_id),
        "duplicate_id_rows_skipped": sum(len(v) for v in sheet_index.duplicate_ids.values()),
        "missing_id_rows_skipped": len(sheet_index.missing_id_rows),
        "quarantined_or_stale_skipped": 0,
        "malformed_lock_rows_held": 0,
        "locked_fields_protected": 0,
        "existing_values_protected": 0,
        "terms_hold_fields_held": 0,
        "low_or_conflict_fields_held": 0,
        "discrepancy_flags_held": 0,
        "eligible_row_updates": 0,
        "eligible_field_updates": 0,
        "eligible_cell_writes": 0,
        "planned_row_updates": 0,
        "planned_cell_writes": 0,
        "rows_deferred_by_limit": 0,
        "stale_acoustic_candidates_skipped": 0,
        "stale_acoustic_key_fields_skipped": 0,
        "catalogue_acoustic_candidates_excluded": 0,
        "mixed_provenance_held": 0,
        "pair_incompatible_fields_held": 0,
        "authority_held_fields": 0,
        "authority_lookup_failed": 0 if authority_ok else 1,
        "durable_decisions_transferred": 0,
        "existing_metadata_transferred": 0,
        "newly_resolved_metadata": 0,
        "confidence_upgrades": 0,
        "corrections": 0,
        "type_only_repair_writes": 0,
        "supporting_review_cells": 0,
        "terms_held_by_family": {},
    }
    bpm_type_only_repairs: List[Dict[str, Any]] = []
    held_by_field: Dict[str, int] = {f: 0 for f in FIELDS}
    terms_held_by_field: Dict[str, int] = {f: 0 for f in FIELDS}
    terms_held_hdrr_fields = 0
    authority_held: List[Dict[str, Any]] = []
    authority_held_by_reason: Dict[str, int] = {code: 0 for code in HOLD_CODES}
    authority_held_by_field: Dict[str, int] = {f: 0 for f in FIELDS}
    field_outcomes: Dict[str, Dict[str, Any]] = {
        f: {"proposed": 0, "sheet_populated": 0, "blocked": {}} for f in FIELDS
    }
    category_counts = {
        CATEGORY_EXISTING_TRANSFERRED: 0,
        CATEGORY_NEWLY_RESOLVED: 0,
        CATEGORY_CONFIDENCE_UPGRADE: 0,
        CATEGORY_CORRECTION: 0,
    }

    sheet_rows = sorted(sheet_index.unique_rows_by_id.items(), key=lambda kv: kv[1][0])
    for position, (fid, (row_num, canon_row)) in enumerate(sheet_rows, start=1):
        if callable(progress):
            progress(position, len(sheet_rows), fid)
        if selected_set is not None and fid not in selected_set:
            continue
        tr = tracks_by_id.get(fid)
        if tr is None or tr.quarantined or tr.content_stale:
            if tr is not None and (tr.quarantined or tr.content_stale):
                counts["quarantined_or_stale_skipped"] += 1
                if selected_set is not None:
                    selection_held.append(fid)
            elif selected_set is not None:
                selection_not_in_inventory.append(fid)
            continue

        states_check, lock_err = parse_lock_states(canon_row)
        if lock_err is not None:
            counts["malformed_lock_rows_held"] += 1
            if selected_set is not None:
                selection_held.append(fid)
            continue

        # Keep ALL non-stale, content-version-matching stored candidates separately for material
        # conflict detection (never for promotion/writing of disabled providers).
        stored_cands_all = [
            c
            for c in db.get_candidates(fid)
            if not c.is_stale
            and (not c.content_version or not tr.metadata.version or c.content_version == tr.metadata.version)
        ]
        all_cands = [
            c
            for c in stored_cands_all
            if canonical_provider_family(c.source_family or c.provider) not in disabled
        ]
        # v2.2.10 hard retirement: ALL acoustic evidence and unknown-provenance candidates are
        # removed before proposal, always (not only in catalogue-only mode).
        retired_acoustic_cands = []
        kept_cands = []
        for _c in all_cands:
            _prov = candidate_provenance_status(_c)
            if _prov.get("hold"):
                retired_acoustic_cands.append(_c)
                if _prov.get("code") == HOLD_ACOUSTIC_RETIRED:
                    counts["retired_acoustic_candidates_excluded"] = counts.get("retired_acoustic_candidates_excluded", 0) + 1
                else:
                    counts["unknown_provenance_candidates_held"] = counts.get("unknown_provenance_candidates_held", 0) + 1
            else:
                kept_cands.append(_c)
        all_cands = kept_cands
        if catalogue_only:
            counts["catalogue_acoustic_candidates_excluded"] += len(retired_acoustic_cands)
        cands, stale_acoustic_dropped, stale_key_fields_dropped = _acoustic_candidates_for_write(all_cands)
        counts["stale_acoustic_candidates_skipped"] += stale_acoustic_dropped
        counts["stale_acoustic_key_fields_skipped"] += stale_key_fields_dropped
        row_authority = {
            "decisions": authority["decisions"].get(fid) or {},
            "locks": authority["locks"].get(fid) or {},
            "conflicts": authority["conflicts"].get(fid) or {},
            "acoustic": authority["acoustic"].get(fid),
        }
        stored_conflicts = evaluate_stored_candidate_conflicts(
            tr,
            stored_cands_all,
            artist_rules=active_rules,
            hdrr_policy=hdrr_policy_from_config(config),
            sheet_genre=canon_row[COL["genre"]],
            sheet_subgenre=canon_row[COL["subgenre"]],
            key_recovery_state=key_states_by_id.get(fid),
        )
        # Durable decisions are consumed as authority, so a resolved key/genre/subgenre is proposed
        # even when the current candidate set no longer supplies it.
        durable_decisions = usable_authority_decisions(row_authority["decisions"])
        # Exclude retired/unverified durable decisions from proposal filling (manual states kept).
        durable_retired_names: List[str] = []
        _kept_durable = {}
        for _dn, _de in durable_decisions.items():
            _dstate = str((_de or {}).get("state") or "").upper()
            _dinfo = classify_durable_decision(_de)
            if _dinfo.get("hold") and _dstate not in ("USER_LOCKED", "MANUAL_OVERRIDE", "VERIFIED", "MANUAL"):
                durable_retired_names.append(_dn)
                continue
            _kept_durable[_dn] = _de
        durable_decisions = _kept_durable
        proposal = build_track_proposal(
            tr.metadata,
            cands,
            artist_rules=active_rules,
            file_id=fid,
            hdrr_policy=hdrr_policy_from_config(config),
        )
        proposal, durable_applied = _apply_durable_proposal(proposal, durable_decisions)
        new_canon_row, f_decisions, changed_fields = planned_row(
            candidates=cands,
            proposal_row=proposal,
            old_row=canon_row,
            save_medium=save_medium,
            provider_terms_cleared=terms_cleared,
            artist_rules=active_rules,
            cleared_families=cleared_fams,
            writable_fields=writable_set,
            field_authority=durable_decisions,
        )

        # Also inspect what WOULD qualify if provider retention terms were cleared (for transparent reporting)
        _, f_decisions_if_terms_ok, changed_if_terms_ok = planned_row(
            candidates=cands,
            proposal_row=proposal,
            old_row=canon_row,
            save_medium=save_medium,
            provider_terms_cleared=True,
            artist_rules=active_rules,
            writable_fields=writable_set,
            field_authority=durable_decisions,
        )

        for f_name in FIELDS:
            dec = f_decisions.get(f_name, "")
            if dec == "LOCKED":
                counts["locked_fields_protected"] += 1
            elif dec in ("EXISTING_UNVERIFIED", "MEDIUM_PROVISIONAL", "HIGH_LOCKED") and f_name not in changed_fields:
                counts["existing_values_protected"] += 1
            elif dec == "EXISTING_CONFLICT_REVIEW":
                counts["existing_values_protected"] += 1
                counts["discrepancy_flags_held"] += 1
                held_by_field[f_name] += 1
                lvl_d, rsn_d = field_decision(cands, f_name, proposal)
                discrepancies_held.append({
                    "row_num": row_num,
                    "file_id": fid,
                    "track_name": tr.name,
                    "field": f_name,
                    "existing_value_preserved": canon_row[COL[f_name]].strip(),
                    "conflicting_proposal_not_written": str(proposal.get(f_name, "") or ""),
                    "confidence": lvl_d,
                    "provenance": _field_provenance_sources(tr, cands, f_name, proposal),
                    "reason": rsn_d,
                })
            elif dec == "TERMS_HOLD":
                counts["terms_hold_fields_held"] += 1
                terms_held_by_field[f_name] += 1
                if "hdrr" in _field_provenance_sources(tr, cands, f_name, proposal):
                    terms_held_hdrr_fields += 1
                if f_name in changed_if_terms_ok:
                    lvl_t, rsn_t = field_decision(cands, f_name, proposal)
                    terms_held_candidates.append({
                        "row_num": row_num,
                        "file_id": fid,
                        "track_name": tr.name,
                        "field": f_name,
                        "before": canon_row[COL[f_name]].strip(),
                        "would_write_if_terms_cleared": str(proposal.get(f_name, "") or ""),
                        "confidence": lvl_t,
                        "provenance": _field_provenance_sources(tr, cands, f_name, proposal),
                        "reason": rsn_t,
                    })
            elif dec == "PAIR_INCOMPATIBLE_HOLD":
                counts["low_or_conflict_fields_held"] += 1
                counts["pair_incompatible_fields_held"] += 1
                held_by_field[f_name] += 1
                lvl_p, rsn_p = field_decision(cands, f_name, proposal)
                if len(low_or_conflict_held) < 50:
                    low_or_conflict_held.append({
                        "row_num": row_num,
                        "file_id": fid,
                        "track_name": tr.name,
                        "field": f_name,
                        "existing_preserved": canon_row[COL[f_name]].strip(),
                        "unwritten_candidate_value": str(proposal.get(f_name, "") or ""),
                        "hdrr_raw_genres": proposal.get("hdrr_raw_genres", []),
                        "confidence": lvl_p,
                        "reason": rsn_p + " (effective genre/subgenre pair is incompatible)",
                    })
            elif dec in ("REVIEW", "REVIEW_HOLD"):
                counts["low_or_conflict_fields_held"] += 1
                held_by_field[f_name] += 1
                prop_v = str(proposal.get(f_name, "") or "")
                r_ev = proposal.get("artist_rule_eval") or {}
                if prop_v or r_ev.get("hdrr_rule_conflict") or proposal.get("hdrr_raw_genres"):
                    if len(low_or_conflict_held) < 50:
                        lvl_l, rsn_l = field_decision(cands, f_name, proposal)
                        low_or_conflict_held.append({
                            "row_num": row_num,
                            "file_id": fid,
                            "track_name": tr.name,
                            "field": f_name,
                            "existing_preserved": canon_row[COL[f_name]].strip(),
                            "unwritten_candidate_value": prop_v or (proposal.get("subgenre_hint", "") if f_name == "subgenre" else ""),
                            "hdrr_raw_genres": proposal.get("hdrr_raw_genres", []),
                            "confidence": lvl_l,
                            "reason": rsn_l,
                        })

        # Double-verify that EVERY field in `changed_fields` is genuinely HIGH or MEDIUM (defense-in-depth!)
        verified_field_changes: List[Dict[str, Any]] = []
        cell_writes: List[Dict[str, Any]] = []
        contract_held_fields: Set[str] = set()
        raw_orig = (raw_rows_by_num or {}).get(row_num)
        candidate_bpms = [
            {
                "family": canonical_provider_family(c.source_family or c.provider),
                "bpm": c.bpm,
            }
            for c in cands
            if c.bpm is not None
        ]
        for f_name in changed_fields:
            ov_set_f = set(proposal.get("artist_rule_override_fields") or [])
            durable_entry = durable_decisions.get(f_name) or {}
            durable_for_field = bool(durable_entry) and values_agree(
                f_name, durable_entry.get("value"), new_canon_row[COL[f_name]]
            )
            if durable_for_field:
                # A durable decision is authority: new-evidence sufficiency is not re-tested, because
                # the decision already passed that gate when it was stored.
                lvl_f = str(durable_entry.get("level") or "MEDIUM").upper()
                rsn_f = (
                    f"durable {str(durable_entry.get('state') or 'resolved').lower()} decision"
                    f" {str(durable_entry.get('reason') or '')}"
                ).strip()
                prov_f = _authority_provenance(durable_entry)
            elif f_name in ov_set_f:
                lvl_f, rsn_f = field_decision(cands, f_name, proposal)
                prov_f = ["artist_rule"]
            else:
                ok_f, lvl_f, rsn_f = evaluate_cleared_field_sufficiency(
                    cands,
                    f_name,
                    proposal,
                    save_medium=save_medium,
                    provider_terms_cleared=terms_cleared,
                    cleared_families=cleared_fams,
                )
                if not ok_f:
                    continue
                cleared_cands_f = (
                    cands
                    if terms_cleared
                    else [
                        c
                        for c in cands
                        if canonical_provider_family(c.source_family or c.provider) in cleared_fams
                    ]
                )
                prov_f = _field_provenance_sources(tr, cleared_cands_f, f_name, proposal)
            # A durable decision that already holds this exact value is the authority for the write:
            # it keeps its own level, and its provenance names the decision instead of pretending a
            # fresh candidate proposed it (the 706 previously resolved values in production).
            durable_decision = row_authority["decisions"].get(f_name) or {}
            durable_transfer = bool(
                durable_decisions.get(f_name)
                and values_agree(f_name, durable_decisions[f_name].get("value"), new_canon_row[COL[f_name]])
            )
            if durable_transfer:
                prov_f = _authority_provenance(durable_decisions[f_name])
                auth_level = str(durable_decisions[f_name].get("level") or "").upper()
                if {"LOW": 1, "MEDIUM": 2, "HIGH": 3}.get(auth_level, 0) >= {
                    "LOW": 1,
                    "MEDIUM": 2,
                    "HIGH": 3,
                }.get(str(lvl_f).upper(), 0):
                    lvl_f = auth_level
            durable_level = str(durable_decision.get("level") or "").upper()
            durable_value = str(durable_decision.get("value") or "").strip()
            durable_agrees = bool(durable_value) and values_agree(
                f_name, durable_value, new_canon_row[COL[f_name]]
            )
            if durable_agrees and durable_level in ("HIGH", "MEDIUM"):
                if {"LOW": 1, "MEDIUM": 2, "HIGH": 3}.get(durable_level, 0) > {
                    "LOW": 1,
                    "MEDIUM": 2,
                    "HIGH": 3,
                }.get(str(lvl_f).upper(), 0):
                    lvl_f = durable_level
            if lvl_f not in ("HIGH", "MEDIUM"):
                continue
            if lvl_f == "MEDIUM" and not save_medium:
                continue
            if catalogue_only and any(str(p) == "local_acoustic" for p in prov_f):
                counts["mixed_provenance_held"] += 1
                continue
            phys_idx = phys_col_map[f_name]
            col_a1 = _col_letter(phys_idx + 1)
            cell_range = f"Tracks!{col_a1}{row_num}"
            before_val = (
                str(raw_orig[phys_idx]) if (raw_orig is not None and phys_idx < len(raw_orig))
                else canon_row[COL[f_name]]
            )
            after_val = sanitize_csv_cell(new_canon_row[COL[f_name]])
            if before_val == after_val:
                continue
            # Inspect optional raw cell type / protection guards before emitting any write.
            raw_cell_info = (raw_cell_types_by_range or {}).get(cell_range) or {}
            before_raw_type = str(raw_cell_info.get("raw_type") or "").strip().lower()
            if not before_raw_type:
                before_raw_type = "empty" if before_val == "" else "unknown"
            if before_raw_type == "formula":
                contract_held_fields.add(f_name)
                counts["authority_held_fields"] += 1
                authority_held_by_field[f_name] += 1
                bucket = field_outcomes[f_name]["blocked"]
                bucket["cell_is_formula"] = bucket.get("cell_is_formula", 0) + 1
                continue
            if protected_ranges:
                from .sheet_live import _is_protected

                if _is_protected(row_num, phys_idx, protected_ranges):
                    contract_held_fields.add(f_name)
                    counts["authority_held_fields"] += 1
                    authority_held_by_field[f_name] += 1
                    bucket = field_outcomes[f_name]["blocked"]
                    bucket["cell_is_protected"] = bucket.get("cell_is_protected", 0) + 1
                    continue
            if f_name == "bpm":
                try:
                    _bpm_int, after_val = normalize_bpm_write_value(after_val)
                except ValueError:
                    contract_held_fields.add(f_name)
                    counts["authority_held_fields"] += 1
                    authority_held_by_field[f_name] += 1
                    bucket = field_outcomes[f_name]["blocked"]
                    bucket["invalid_bpm_value"] = bucket.get("invalid_bpm_value", 0) + 1
                    continue
            stored_conflict_for_field = stored_conflicts.get(f_name)
            if (
                f_name == "bpm"
                and not stored_conflict_for_field
                and "_bpm_full_resolved" in stored_conflicts
                and not values_agree("bpm", stored_conflicts["_bpm_full_resolved"].get("value"), after_val)
            ):
                stored_conflict_for_field = {
                    "code": HOLD_TEMPO_CONFLICT,
                    "reason": (
                        "proposed BPM disagrees with full stored recording-supported BPM evidence "
                        f"({after_val} vs {stored_conflicts['_bpm_full_resolved'].get('value')})"
                    ),
                }
            contract = evaluate_change(
                f_name,
                before=before_val,
                after=after_val,
                level=lvl_f,
                provenance=prov_f,
                proposal=proposal,
                decision=row_authority["decisions"].get(f_name),
                lock=row_authority["locks"].get(f_name),
                conflicts=row_authority["conflicts"].get(f_name) or [],
                acoustic_row=row_authority["acoustic"] if f_name in ("bpm", "key") else None,
                candidate_bpms=candidate_bpms if f_name == "bpm" else None,
                identity_known=bool(tr.metadata.artist and tr.metadata.title),
                resolved_value=(durable_decisions.get(f_name) or {}).get("value", ""),
                authority_lookup_failed=not authority_ok,
                stored_conflict=stored_conflict_for_field,
            )
            if contract["outcome"] != OUTCOME_WRITE:
                code = str(contract["code"] or "unspecified")
                contract_held_fields.add(f_name)
                counts["authority_held_fields"] += 1
                authority_held_by_reason[code] = authority_held_by_reason.get(code, 0) + 1
                authority_held_by_field[f_name] += 1
                bucket = field_outcomes[f_name]["blocked"]
                bucket[code] = bucket.get(code, 0) + 1
                if len(authority_held) < 100:
                    authority_held.append(
                        {
                            "row_num": row_num,
                            "file_id": fid,
                            "track_name": tr.name,
                            "field": f_name,
                            "before": before_val,
                            "proposed": after_val,
                            "confidence": lvl_f,
                            "provenance": prov_f,
                            "code": code,
                            "reason": contract["reason"],
                            "durable_value": contract["authority"].get("durable_value", ""),
                            "durable_state": contract["authority"].get("durable_state", ""),
                        }
                    )
                continue
            category_counts[contract["category"]] = (
                category_counts.get(contract["category"], 0) + 1
            )
            if durable_transfer:
                counts["durable_decisions_transferred"] += 1
            value_type = "number" if f_name == "bpm" else "string"
            verified_field_changes.append({
                "field": f_name,
                "column": col_a1,
                "range": cell_range,
                "before": before_val,
                "after": after_val,
                "value_type": value_type,
                "before_value_type": before_raw_type,
                "type_only_repair": False,
                "confidence": lvl_f,
                "decision_state": (
                    str(durable_decision.get("state") or "")
                    if durable_agrees
                    and str(durable_decision.get("state") or "").upper()
                    in ("HIGH_LOCKED", "USER_LOCKED", "VERIFIED", "ACCEPTED")
                    else f_decisions.get(f_name, "")
                ),
                "provenance": prov_f,
                "provenance_class": provenance_class(prov_f),
                "authority_transfer": bool(durable_transfer),
                "reason": rsn_f,
                "category": contract["category"],
            })
            cell_writes.append({
                "range": cell_range,
                "col_index_0": phys_idx,
                "field": f_name,
                "before": before_val,
                "after": after_val,
                "value_type": value_type,
                "before_value_type": before_raw_type,
                "type_only_repair": False,
            })

        # Guarded BPM type-only repair detection for existing known-correct BPMs stored as text.
        # Runs ONLY when authoritative raw cell types are supplied, preserves numeric cells as
        # no-ops, respects manual locks / formulas / protected ranges / conflicts, and never
        # performs arbitrary mass conversion of unverified historical cells.
        if (
            raw_cell_types_by_range
            and "bpm" in writable_set
            and "bpm" not in {str(c.get("field") or "") for c in verified_field_changes}
            and "bpm" not in contract_held_fields
            and "bpm" not in stored_conflicts
            and authority_ok
        ):
            bpm_phys = phys_col_map["bpm"]
            bpm_col_a1 = _col_letter(bpm_phys + 1)
            bpm_range = f"Tracks!{bpm_col_a1}{row_num}"
            bpm_raw_info = raw_cell_types_by_range.get(bpm_range) or {}
            bpm_raw_type = str(bpm_raw_info.get("raw_type") or "").strip().lower()
            bpm_dec = str(f_decisions.get("bpm") or "").upper()
            bpm_protected = False
            if protected_ranges:
                from .sheet_live import _is_protected

                bpm_protected = _is_protected(row_num, bpm_phys, protected_ranges)
            bpm_locked = bool(
                row_authority["locks"].get("bpm")
                or bpm_dec in ("LOCKED", "REVIEW_HOLD", "LOCK_ERROR_HOLD")
                or str((row_authority["decisions"].get("bpm") or {}).get("state") or "").upper()
                in ("USER_LOCKED", "MANUAL_OVERRIDE", "MANUAL")
            )
            if bpm_raw_type == "string" and not bpm_protected and not bpm_locked:
                orig_raw = str(bpm_raw_info.get("raw_value") if bpm_raw_info.get("raw_value") is not None else "")
                if orig_raw == "":
                    orig_raw = (
                        str(raw_orig[bpm_phys])
                        if (raw_orig is not None and bpm_phys < len(raw_orig))
                        else canon_row[COL["bpm"]]
                    )
                if re.fullmatch(r"\s*\d+\s*", orig_raw):
                    cell_int = int(orig_raw.strip())
                    if 40 <= cell_int <= 350:
                        # Require a verified/accepted engine BPM that agrees with the existing text integer.
                        known_bpm_val = ""
                        known_bpm_lvl = ""
                        known_bpm_prov: List[str] = []
                        dur_bpm = durable_decisions.get("bpm") or {}
                        if dur_bpm and values_agree("bpm", dur_bpm.get("value"), cell_int):
                            known_bpm_val = str(cell_int)
                            known_bpm_lvl = str(dur_bpm.get("level") or "MEDIUM").upper()
                            known_bpm_prov = _authority_provenance(dur_bpm)
                        else:
                            ok_b, lvl_b, _rsn_b = evaluate_cleared_field_sufficiency(
                                cands,
                                "bpm",
                                proposal,
                                save_medium=save_medium,
                                provider_terms_cleared=terms_cleared,
                                cleared_families=cleared_fams,
                            )
                            if (
                                ok_b
                                and lvl_b in ("HIGH", "MEDIUM")
                                and values_agree("bpm", proposal.get("bpm"), cell_int)
                            ):
                                known_bpm_val = str(cell_int)
                                known_bpm_lvl = lvl_b
                                cleared_cands_b = (
                                    cands
                                    if terms_cleared
                                    else [
                                        c
                                        for c in cands
                                        if canonical_provider_family(c.source_family or c.provider) in cleared_fams
                                    ]
                                )
                                known_bpm_prov = _field_provenance_sources(tr, cleared_cands_b, "bpm", proposal)
                        if known_bpm_val and not (catalogue_only and "local_acoustic" in known_bpm_prov):
                            repair_contract = evaluate_change(
                                "bpm",
                                before=orig_raw,
                                after=known_bpm_val,
                                level=known_bpm_lvl,
                                provenance=known_bpm_prov,
                                proposal=proposal,
                                decision=row_authority["decisions"].get("bpm"),
                                lock=row_authority["locks"].get("bpm"),
                                conflicts=row_authority["conflicts"].get("bpm") or [],
                                acoustic_row=row_authority["acoustic"],
                                candidate_bpms=candidate_bpms,
                                identity_known=bool(tr.metadata.artist and tr.metadata.title),
                                resolved_value=(durable_decisions.get("bpm") or {}).get("value", ""),
                                authority_lookup_failed=not authority_ok,
                                stored_conflict=stored_conflicts.get("bpm"),
                            )
                            if repair_contract["outcome"] == OUTCOME_WRITE:
                                counts["type_only_repair_writes"] += 1
                                repair_fc = {
                                    "field": "bpm",
                                    "column": bpm_col_a1,
                                    "range": bpm_range,
                                    "before": orig_raw,
                                    "after": str(cell_int),
                                    "value_type": "number",
                                    "before_value_type": "string",
                                    "type_only_repair": True,
                                    "confidence": known_bpm_lvl,
                                    "decision_state": bpm_dec or "MEDIUM_PROVISIONAL",
                                    "provenance": known_bpm_prov,
                                    "provenance_class": provenance_class(known_bpm_prov),
                                    "authority_transfer": bool(dur_bpm and values_agree("bpm", dur_bpm.get("value"), cell_int)),
                                    "reason": "type-only BPM repair: verified integer BPM stored as text string",
                                    "category": "type_only_repair",
                                }
                                verified_field_changes.append(repair_fc)
                                cell_writes.append({
                                    "range": bpm_range,
                                    "col_index_0": bpm_phys,
                                    "field": "bpm",
                                    "before": orig_raw,
                                    "after": str(cell_int),
                                    "value_type": "number",
                                    "before_value_type": "string",
                                    "type_only_repair": True,
                                })
                                bpm_type_only_repairs.append({
                                    "row_num": row_num,
                                    "file_id": fid,
                                    "track_name": tr.name,
                                    "range": bpm_range,
                                    "before": orig_raw,
                                    "after": str(cell_int),
                                    "before_value_type": "string",
                                    "value_type": "number",
                                    "confidence": known_bpm_lvl,
                                    "provenance": known_bpm_prov,
                                })

        # Explain every writable field on this row: proposed, already populated in the Sheet, or held
        # for one named reason. This is what separates "already populated" from "genuinely blocked".
        changed_names = {str(change.get("field") or "") for change in verified_field_changes}
        for f_name in FIELDS:
            if f_name in changed_names:
                field_outcomes[f_name]["proposed"] += 1
                continue
            if f_name in contract_held_fields:
                continue
            canon_val = canon_row[COL[f_name]].strip()
            if canon_val and not is_placeholder(f_name, canon_val):
                field_outcomes[f_name]["sheet_populated"] += 1
                continue
            bucket = field_outcomes[f_name]["blocked"]
            reason_bucket = _outcome_bucket_for_decision(f_decisions.get(f_name, ""))
            bucket[reason_bucket] = bucket.get(reason_bucket, 0) + 1

        if not verified_field_changes:
            if selected_set is not None:
                selection_no_change.append(fid)
            continue

        # Also include provenance/lock/review audit columns Q:Z (indices 16..25) on updated rows when compatible
        # Do not rewrite unrelated review columns when a row has ONLY a BPM type-only repair.
        has_non_repair_change = any(not bool(c.get("type_only_repair")) for c in verified_field_changes)
        if review_cols_compatible and has_non_repair_change:
            for rev_idx in range(16, 27):
                before_rev = (
                    str(raw_orig[rev_idx]) if (raw_orig is not None and rev_idx < len(raw_orig))
                    else (canon_row[rev_idx] if rev_idx < len(canon_row) else "")
                )
                after_rev = sanitize_csv_cell(new_canon_row[rev_idx] if rev_idx < len(new_canon_row) else "")
                if before_rev != after_rev:
                    col_a1 = _col_letter(rev_idx + 1)
                    cell_writes.append({
                        "range": f"Tracks!{col_a1}{row_num}",
                        "col_index_0": rev_idx,
                        "field": "",
                        "before": before_rev,
                        "after": after_rev,
                        "value_type": "string",
                        "before_value_type": "empty" if before_rev == "" else "string",
                        "type_only_repair": False,
                    })

        counts["eligible_row_updates"] += 1
        counts["eligible_field_updates"] += len(verified_field_changes)
        counts["eligible_cell_writes"] += len(cell_writes)

        proposed_row_updates.append({
            "row_num": row_num,
            "file_id": fid,
            "drive_id_col_0": phys_drive_col,
            "track_name": tr.name,
            "field_changes": verified_field_changes,
            "cell_writes": cell_writes,
            "review_star": new_canon_row[16],
            "review_reasons": new_canon_row[17],
        })

    # Bound the live pilot: the plan may propose at most `max_row_updates` rows. Everything else is
    # explicitly deferred (not silently dropped) so the remaining volume stays auditable.
    proposed_row_updates.sort(key=lambda item: int(item["row_num"]))
    eligible_rows_total = len(proposed_row_updates)
    # v2.2.3: a master preview lists the whole eligible library (one approval), while execution
    # still writes at most SHEETS_BATCH_HARD_CAP rows per internal batch. The legacy pilot bound is
    # unchanged whenever master_preview is off.
    if master_preview:
        limit = max(1, int(max_row_updates))
    else:
        limit = max(1, min(int(max_row_updates), SHEETS_BATCH_HARD_CAP))
    deferred_row_updates = proposed_row_updates[limit:]
    proposed_row_updates = proposed_row_updates[:limit]
    counts["eligible_row_updates"] = eligible_rows_total
    counts["planned_row_updates"] = len(proposed_row_updates)
    counts["rows_deferred_by_limit"] = len(deferred_row_updates)
    counts["planned_cell_writes"] = sum(len(item["cell_writes"]) for item in proposed_row_updates)

    header_writes: List[Dict[str, Any]] = []
    if proposed_row_updates and review_headers_missing:
        for off, h_name in enumerate(EXTRA_HEADERS):
            col_idx = 16 + off
            cur_h = padded_headers[col_idx]
            if cur_h != h_name:
                col_a1 = _col_letter(col_idx + 1)
                header_writes.append({
                    "range": f"Tracks!{col_a1}1",
                    "col_index_0": col_idx,
                    "before": cur_h,
                    "after": h_name,
                })

    # Terms-held candidates are split by evidence family so a 310 total (286 AudioMeta + 24 HDRR)
    # can be reconciled without opening every candidate row.
    terms_held_by_family: Dict[str, int] = {}
    for entry in terms_held_candidates:
        families = [str(p) for p in (entry.get("provenance") or [])]
        if not families:
            families = ["unknown"]
        for family in families:
            terms_held_by_family[family] = terms_held_by_family.get(family, 0) + 1
    counts["terms_held_by_family"] = dict(sorted(terms_held_by_family.items()))
    counts["supporting_review_cells"] = sum(
        max(0, len(item["cell_writes"]) - len(item["field_changes"]))
        for item in proposed_row_updates
    )
    counts["existing_metadata_transferred"] = category_counts[CATEGORY_EXISTING_TRANSFERRED]
    counts["newly_resolved_metadata"] = category_counts[CATEGORY_NEWLY_RESOLVED]
    counts["confidence_upgrades"] = category_counts[CATEGORY_CONFIDENCE_UPGRADE]
    counts["corrections"] = category_counts[CATEGORY_CORRECTION]

    # v2.2.4: each field can be approved on its own. These sub-plans are advisory digests over one
    # field's cells; the executable digest comes from rebuilding the preview with that field and the
    # listed file IDs, which is the documented approval path.
    field_plans: Dict[str, Dict[str, Any]] = {}
    for f_name in field_list:
        field_items: List[Dict[str, Any]] = []
        for item in proposed_row_updates:
            changes = [c for c in item["field_changes"] if str(c.get("field")) == f_name]
            if not changes:
                continue
            cells = [
                w
                for w in item["cell_writes"]
                if int(w.get("col_index_0", -1)) == int(phys_col_map[f_name])
            ]
            field_items.append(
                {
                    "row_num": int(item["row_num"]),
                    "file_id": str(item["file_id"]),
                    "field_changes": changes,
                    "cell_writes": cells,
                }
            )
        field_plans[f_name] = {
            "field": f_name,
            "rows": len(field_items),
            "cells": sum(len(entry["cell_writes"]) for entry in field_items),
            "file_ids": [entry["file_id"] for entry in field_items],
            "sub_plan_sha256": _compute_preview_sha256(
                config.sheet_id,
                field_items,
                [],
                scope={
                    "selected_file_ids": sorted(selected_ids or []),
                    "fields": [f_name],
                    "catalogue_only": bool(catalogue_only),
                    "field_plan": f_name,
                },
            ),
            "executable": bool(field_items),
            "note": (
                "Approve this field by rebuilding the preview with writable_fields=['"
                f"{f_name}'] and file_ids as listed; that rebuild produces the executable digest."
                if field_items
                else "No eligible writes for this field."
            ),
        }

    approved_ar_rows = [
        artist_rule_to_sheet_row(r)
        for r in all_configured_rules
        if r.approval_status == "approved"
    ]
    preview_scope = _preview_scope(
        {"selected_file_ids": selected_ids, "pilot_fields": field_list, "catalogue_only": catalogue_only}
    )
    preview_sha = _compute_preview_sha256(
        config.sheet_id, proposed_row_updates, header_writes, scope=preview_scope
    )
    selection_report: Dict[str, Any] = {"mode": "all"}
    if selected_set is not None:
        selection_report = {
            "mode": "file_id",
            "requested_file_ids": list(selected_ids or []),
            "matched_file_ids": matched_ids,
            "missing_from_sheet": selection_missing,
            "ambiguous_in_sheet": selection_ambiguous,
            "not_in_inventory": selection_not_in_inventory,
            "held_quarantined_or_stale": selection_held,
            "no_change": selection_no_change,
            "planned_file_ids": [str(item["file_id"]) for item in proposed_row_updates],
            "deferred_by_limit": [str(item["file_id"]) for item in deferred_row_updates],
        }
    pilot_gates = {
        "explicit_approval": {
            "status": "REQUIRED",
            "detail": "A live Tracks write still requires the exact preview_sha256 from this file.",
        },
        "catalogue_only": {
            "status": "GO" if catalogue_only else "NOT_CHECKED",
            "detail": (
                "Acoustic candidates were excluded before proposal; only catalogue/embedded/artist-rule "
                "provenance can contribute."
                if catalogue_only
                else "Preview is not restricted to catalogue-only evidence."
            ),
        },
        "acoustic_validation": {
            "status": "RETIRED",
            "detail": (
                "All acoustic evidence is retired by owner policy (v2.2.10). Acoustic candidates and "
                "acoustic-derived durable decisions were excluded; only independently supported "
                "catalogue/embedded/manual values can remain eligible."
            ),
        },
        "provider_terms": {
            "status": "GO" if terms_cleared else "RESTRICTED",
            "detail": "Provider retention terms remain enforced per field.",
        },
        "identity_and_locks": {
            "status": "ENFORCED",
            "detail": "Exact Drive ID, lock, existing-value, disagreement and term checks remain active.",
        },
    }

    return {
        "schema_valid": True,
        "schema_error": "",
        "spreadsheet_id": config.sheet_id,
        "generated_utc": _utc_iso(),
        "approval_id": uuid.uuid4().hex,
        "approval_created_utc": _utc_iso(),
        "provider_terms_cleared": terms_cleared,
        "cleared_providers": sorted(cleared_fams),
        "licensing_audit": licensing_audit,
        "save_medium": save_medium,
        "forced_drive_dry_run": True,
        "tracks_live_write_requires_approval": True,
        "selected_file_ids": selected_ids,
        "pilot_fields": field_list,
        "catalogue_only": bool(catalogue_only),
        "acoustic_retirement": describe_retirement(),
        "retired_acoustic_candidates_excluded": int(counts.get("retired_acoustic_candidates_excluded", 0) or 0),
        "unknown_provenance_candidates_held": int(counts.get("unknown_provenance_candidates_held", 0) or 0),
        "durable_retired_excluded": sorted(set(durable_retired_names)),
        "selection": selection_report,
        "pilot_gates": pilot_gates,
        "max_row_updates": limit,
        "batch_hard_cap": SHEETS_BATCH_HARD_CAP,
        "master_preview": bool(master_preview),
        "truncated_by_limit": bool(deferred_row_updates),
        "deferred_row_nums": [int(item["row_num"]) for item in deferred_row_updates],
        "preview_sha256": preview_sha,
        "summary": {
            **counts,
            "field_contract_version": FIELD_CONTRACT_VERSION,
            "authority_complete": authority_ok,
            "authority_lookup_errors": list(authority.get("errors") or []),
            "field_plans": field_plans,
            "field_outcomes": field_outcomes,
            "authority_held_by_reason": authority_held_by_reason,
            "authority_held_by_field": authority_held_by_field,
            "write_categories": category_counts,
            "terms_held_field_candidates_count": len(terms_held_candidates),
            "terms_held_by_field": terms_held_by_field,
            "terms_held_hdrr_fields": terms_held_hdrr_fields,
            "held_by_field": held_by_field,
            "writable_fields": field_list,
            "approved_artist_rules_count": len(approved_ar_rows),
            "review_header_writes_needed": len(header_writes),
        },
        "header_writes": header_writes,
        "proposed_row_updates": proposed_row_updates,
        "bpm_type_only_repairs": bpm_type_only_repairs,
        "authority_held": authority_held,
        "terms_held_candidates": terms_held_candidates,
        "discrepancies_held_for_review": discrepancies_held,
        "low_or_conflict_held_sample": low_or_conflict_held,
        "artist_rules_tab_preview": {
            "tab_name": ARTIST_RULES_TAB_NAME,
            "headers": list(ARTIST_RULES_HEADERS),
            "rows": approved_ar_rows,
        },
    }


def sync_artist_rules_to_sheet(
    config: Config,
    db: Database,
    controlled_sheets: Any,
    rules: Optional[List[ArtistRule]] = None,
    backup_dir: Optional[Path] = None,
    tab_name: str = ARTIST_RULES_TAB_NAME,
) -> Dict[str, Any]:
    """
    Controlled, backed-up write of approved `ArtistRule`s to the Google Sheets `Artist_Rules` tab.
    Never writes unapproved/rejected suggestions and never touches the `Tracks` tab.
    """
    target_rules = (
        [r for r in rules if r.approval_status == "approved"]
        if rules is not None
        else [r for r in load_artist_rules(db=db, config=config, active_only=False) if r.approval_status == "approved"]
    )
    grid = [list(ARTIST_RULES_HEADERS)] + [artist_rule_to_sheet_row(r) for r in target_rules]

    spreadsheet_id = config.sheet_id
    meta = controlled_sheets.get_spreadsheet_metadata(spreadsheet_id)
    existing_tabs = {
        s.get("properties", {}).get("title", ""): s.get("properties", {})
        for s in meta.get("sheets", [])
    }
    tab_existed = tab_name in existing_tabs
    prior_values: List[List[str]] = []
    if tab_existed:
        prior_values = controlled_sheets.read_values(spreadsheet_id, f"'{tab_name}'!A1:R500")

    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    manifest_id = f"sheets_artist_rules_{ts}"
    b_dir = backup_dir or (config.config_dir / "sheets_write_backups")
    b_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(b_dir, stat.S_IRWXU)
    except OSError:
        pass
    backup_file = b_dir / f"{manifest_id}.json"
    manifest_payload = {
        "manifest_id": manifest_id,
        "kind": "artist_rules_tab_sync",
        "spreadsheet_id": spreadsheet_id,
        "tab_name": tab_name,
        "tab_existed_before": tab_existed,
        "before_values": prior_values,
        "after_values": grid,
        "created_utc": _utc_iso(),
    }
    backup_file.write_text(json.dumps(manifest_payload, indent=2, ensure_ascii=False), encoding="utf-8")
    try:
        os.chmod(backup_file, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    db.save_rollback_manifest(manifest_id, "pre_write_ready", {**manifest_payload, "backup_file": str(backup_file)})

    if not tab_existed:
        controlled_sheets.ensure_tab_exists(spreadsheet_id, tab_name, rows=max(50, len(grid) + 10), cols=len(ARTIST_RULES_HEADERS))

    # Clear trailing rows if previous tab had more rows than `grid`, else overwrite `A1:R<len(grid)>`
    write_rows = list(grid)
    if len(prior_values) > len(grid):
        blank_row = [""] * len(ARTIST_RULES_HEADERS)
        write_rows.extend(blank_row for _ in range(len(prior_values) - len(grid)))

    end_col = _col_letter(len(ARTIST_RULES_HEADERS))
    target_range = f"'{tab_name}'!A1:{end_col}{len(write_rows)}"
    controlled_sheets.write_values_raw(spreadsheet_id, target_range, write_rows)
    db.save_rollback_manifest(manifest_id, "applied", {**manifest_payload, "backup_file": str(backup_file)})

    return {
        "manifest_id": manifest_id,
        "tab_name": tab_name,
        "tab_created": not tab_existed,
        "rules_written": len(target_rules),
        "backup_file": str(backup_file),
    }


# --- Durable apply/rollback lifecycle ----------------------------------------------------------
#
# One marker per *content digest* records the approval/execution lifecycle, because the content SHA is
# what a human approves while an approval id identifies one specific generation of that preview. The
# marker keeps every historical approval and state so a consumed approval can never be replayed, while
# a genuinely fresh preview may legitimately re-apply identical content after a verified rollback.
# No schema change is needed: the lifecycle is a field inside the stored JSON payload.

def apply_marker_id(preview_sha256: str) -> str:
    """Stable marker id for a content digest (unchanged from v2.0.7 for existing databases)."""
    return f"{APPLY_MARKER_PREFIX}{str(preview_sha256 or '')[:16]}"


def apply_record_state(record: Optional[Dict[str, Any]]) -> str:
    """Normalise a stored marker to a lifecycle state. v2.0.7 markers predate the `state` field."""
    if not record or record.get("kind") != APPLY_MARKER_KIND:
        return ""
    return str(record.get("state") or "").strip() or APPLY_STATE_APPLIED


def serialize_cell_value(value: Any, *, field: str = "", value_type: str = "") -> Any:
    """Serialize one cell value for Google Sheets ``valueInputOption='RAW'``.

    * ``value_type == 'number'`` (v2.2.8 integer BPM writes & type-only repairs) returns a true
      Python ``int`` so Google Sheets stores ``userEnteredValue.numberValue``.
    * ``value_type == 'string'`` (Camelot keys, genres, subgenres, or restoring a string-typed
      cell during rollback) returns ``str``.
    * Empty values always return ``""``.
    * Legacy untyped v2.2.7 queues (``value_type == ''``) preserve exact legacy string semantics
      without silently mutating historical payloads.
    """
    if value is None:
        return ""
    text = str(value).strip()
    if text == "":
        return ""
    vtype = str(value_type or "").strip().lower()
    if vtype == "number":
        if isinstance(value, bool):
            raise PreWriteRefusalError(
                f"Refusing numeric serialization for field {field!r}: boolean value {value!r} is not numeric."
            )
        try:
            fval = float(text)
        except ValueError as exc:
            raise PreWriteRefusalError(
                f"Refusing numeric serialization for field {field!r}: value {value!r} is not numeric."
            ) from exc
        if not math.isfinite(fval) or not fval.is_integer():
            raise PreWriteRefusalError(
                f"Refusing integer BPM serialization for field {field!r}: value {value!r} is not an integer."
            )
        ival = int(fval)
        if str(field or "").strip().lower() == "bpm" and not (40 <= ival <= 350):
            raise PreWriteRefusalError(
                f"Refusing integer BPM serialization for field {field!r}: value {ival} is outside valid BPM bounds (40..350)."
            )
        return ival
    if vtype == "float":
        try:
            return float(text)
        except ValueError:
            return str(value)
    return str(value)


def _classify_raw_cell_value(cell: Any) -> Tuple[str, str]:
    """Return ``(canonical_text, raw_type)`` from an ``UNFORMATTED_VALUE`` cell."""
    if cell is None or cell == "":
        return "", "empty"
    if isinstance(cell, bool):
        return str(cell), "bool"
    if isinstance(cell, int):
        return str(cell), "number"
    if isinstance(cell, float):
        if cell.is_integer():
            return str(int(cell)), "number"
        return str(cell), "number"
    s = str(cell)
    if s.startswith("="):
        return s, "formula"
    return s, "string" if s != "" else "empty"


def _apply_cells(
    row_updates: Iterable[Dict[str, Any]], header_writes: Optional[Iterable[Dict[str, Any]]]
) -> List[Dict[str, Any]]:
    """Flatten an approved preview into the exact cells a write or rollback touches."""
    cells: List[Dict[str, Any]] = []
    for hw in header_writes or []:
        cells.append({
            "range": str(hw["range"]),
            "row_num": 0,
            "col_index_0": int(hw["col_index_0"]),
            "before": str(hw.get("before", "")),
            "after": str(hw.get("after", "")),
            "value_type": "string",
            "before_value_type": "string" if str(hw.get("before", "")) else "empty",
            "field": "",
            "type_only_repair": False,
            "kind": "header",
        })
    for item in row_updates or []:
        fc_by_range = {
            str(fc.get("range") or ""): fc for fc in (item.get("field_changes") or [])
        }
        for cw in item.get("cell_writes") or []:
            rng = str(cw["range"])
            fc = fc_by_range.get(rng) or {}
            before_str = str(cw.get("before", ""))
            cells.append({
                "range": rng,
                "row_num": int(item["row_num"]),
                "col_index_0": int(cw["col_index_0"]),
                "before": before_str,
                "after": str(cw.get("after", "")),
                "value_type": str(cw.get("value_type") or ""),
                "before_value_type": str(
                    cw.get("before_value_type") or ("empty" if before_str == "" else "")
                ),
                "field": str(cw.get("field") or fc.get("field") or ""),
                "type_only_repair": bool(cw.get("type_only_repair", False)),
                "kind": "cell",
            })
    return cells


def _read_single_cells_typed(
    controlled_sheets: Any, spreadsheet_id: str, ranges: Iterable[str]
) -> Tuple[Optional[Dict[str, str]], Dict[str, str], bool, str]:
    """Read exact canonical values AND raw entered cell types when the transport supports it.

    Returns ``(values_by_range, types_by_range, type_check_supported, error)``.
    Uses ``read_cells_user_entered`` (Google Sheets ``userEnteredValue``) when available,
    falling back to ``batch_read_values(..., value_render_option='UNFORMATTED_VALUE')``, and
    finally to legacy string-only ``_read_single_cells`` (``type_check_supported=False``).
    """
    range_list = list(ranges)
    if not range_list:
        return {}, {}, True, ""
    if callable(getattr(controlled_sheets, "read_cells_user_entered", None)):
        try:
            uev_map = controlled_sheets.read_cells_user_entered(spreadsheet_id, range_list)
            if isinstance(uev_map, dict):
                values: Dict[str, str] = {}
                types: Dict[str, str] = {}
                for rng in range_list:
                    info = uev_map.get(rng)
                    if not isinstance(info, Mapping) or not info.get("raw_type"):
                        values[rng] = ""
                        types[rng] = "unknown"
                        continue
                    raw_type = str(info.get("raw_type"))
                    raw_val = info.get("raw_value", "")
                    if raw_type == "empty":
                        values[rng] = ""
                    elif raw_type == "unknown":
                        values[rng] = ""
                    elif raw_type == "number":
                        if isinstance(raw_val, bool):
                            values[rng] = str(raw_val)
                            raw_type = "bool"
                        elif isinstance(raw_val, float) and math.isfinite(raw_val) and raw_val.is_integer():
                            values[rng] = str(int(raw_val))
                        else:
                            values[rng] = str(raw_val)
                    else:
                        values[rng] = "" if raw_val is None else str(raw_val)
                    types[rng] = raw_type
                return values, types, True, ""
        except Exception as exc:  # pragma: no cover - transport failure path
            return None, {}, False, str(exc)

    # Check if batch_read_values accepts value_render_option explicitly (e.g. ControlledSheetsService)
    brv = getattr(controlled_sheets, "batch_read_values", None)
    if callable(brv):
        import inspect

        try:
            params = inspect.signature(brv).parameters
            if "value_render_option" in params:
                raw = brv(spreadsheet_id, range_list, value_render_option="UNFORMATTED_VALUE")
                if not isinstance(raw, list) or len(raw) != len(range_list):
                    return None, {}, False, "read-back returned an unexpected number of ranges"
                values = {}
                types = {}
                for rng, chunk in zip(range_list, raw):
                    if not isinstance(chunk, list):
                        return None, {}, False, f"read-back for {rng} was not a list"
                    if not chunk:
                        values[rng] = ""
                        types[rng] = "empty"
                    elif len(chunk) == 1 and isinstance(chunk[0], list) and len(chunk[0]) == 1:
                        c_val, c_type = _classify_raw_cell_value(chunk[0][0])
                        values[rng] = c_val
                        types[rng] = c_type
                    else:
                        return None, {}, False, f"read-back for {rng} did not return exactly one cell"
                return values, types, True, ""
        except Exception as exc:  # pragma: no cover
            return None, {}, False, str(exc)

    vals, err = _read_single_cells(controlled_sheets, spreadsheet_id, range_list)
    if vals is None:
        return None, {}, False, err
    return vals, {rng: ("empty" if v == "" else "unknown") for rng, v in vals.items()}, False, ""


def _read_single_cells(
    controlled_sheets: Any, spreadsheet_id: str, ranges: Iterable[str]
) -> Tuple[Optional[Dict[str, str]], str]:
    """
    Strict single-cell read-back used to *verify* a write.

    Returns `(values_by_range, "")`, or `(None, reason)` when the client cannot answer one cell at a
    time. An empty result for a single-cell range means an empty cell, not an unavailable read.
    """
    range_list = list(ranges)
    if not range_list:
        return {}, ""
    try:
        if hasattr(controlled_sheets, "batch_read_values"):
            raw = controlled_sheets.batch_read_values(spreadsheet_id, range_list)
        elif hasattr(controlled_sheets, "read_values"):
            raw = [controlled_sheets.read_values(spreadsheet_id, rng) for rng in range_list]
        else:
            return None, "service does not expose a read-back method"
        if not isinstance(raw, list) or len(raw) != len(range_list):
            return None, "read-back returned an unexpected number of ranges"
        values: Dict[str, str] = {}
        for rng, chunk in zip(range_list, raw):
            if not isinstance(chunk, list):
                return None, f"read-back for {rng} was not a list"
            if not chunk:
                values[rng] = ""
            elif len(chunk) == 1 and isinstance(chunk[0], list) and len(chunk[0]) == 1:
                cell = chunk[0][0]
                values[rng] = "" if cell is None else str(cell)
            else:
                return None, f"read-back for {rng} did not return exactly one cell"
        return values, ""
    except Exception as exc:  # pragma: no cover - transport failure path
        return None, str(exc)


def _read_cells_for_guard(
    controlled_sheets: Any, spreadsheet_id: str, cells: List[Dict[str, Any]]
) -> Tuple[Optional[Dict[str, str]], str]:
    """
    Read current cell values for crash reconciliation and rollback/manual-edit protection.

    Strict single-cell reads are preferred. When the client cannot answer a single cell, the target
    rows are read and the column is extracted, because deciding whether a human edited a cell must not
    silently degrade to "unknown". Returns `(values_by_range, "")` or `(None, reason)`.
    """
    values, read_err = _read_single_cells(controlled_sheets, spreadsheet_id, [c["range"] for c in cells])
    if values is not None:
        return values, ""
    # Header cells carry row_num 0 and live on row 1.
    rows = sorted({1 if int(c["row_num"]) <= 0 else int(c["row_num"]) for c in cells})
    if not rows:
        return None, read_err
    try:
        row_ranges = [f"Tracks!A{r}:AA{r}" for r in rows]
        if hasattr(controlled_sheets, "batch_read_values"):
            raw = controlled_sheets.batch_read_values(spreadsheet_id, row_ranges)
        elif hasattr(controlled_sheets, "read_values"):
            raw = [controlled_sheets.read_values(spreadsheet_id, rng) for rng in row_ranges]
        else:
            return None, read_err
        if not isinstance(raw, list) or len(raw) != len(rows):
            return None, read_err
        by_row: Dict[int, List[Any]] = {}
        for r_num, chunk in zip(rows, raw):
            if not isinstance(chunk, list) or not chunk:
                return None, read_err
            row_vals = chunk[0] if isinstance(chunk[0], list) else chunk
            if not isinstance(row_vals, list):
                return None, read_err
            by_row[r_num] = row_vals
        out: Dict[str, str] = {}
        for c in cells:
            row_num = int(c["row_num"])
            r_num, idx = (1 if row_num <= 0 else row_num), int(c["col_index_0"])
            row_vals = by_row[r_num]
            if idx >= len(row_vals):
                return None, read_err
            cell = row_vals[idx]
            out[c["range"]] = "" if cell is None else str(cell)
        return out, ""
    except Exception as exc:  # pragma: no cover - transport failure path
        return None, str(exc)


def _extract_range_tab(range_name: str, default: str = "Tracks") -> str:
    text = str(range_name or "").strip()
    if "!" not in text:
        return default
    tab_part = text.split("!", 1)[0].strip()
    if tab_part.startswith("'") and tab_part.endswith("'") and len(tab_part) >= 2:
        tab_part = tab_part[1:-1].replace("''", "'")
    return tab_part or default


def _verify_row_identities(
    controlled_sheets: Any,
    spreadsheet_id: str,
    row_updates: Sequence[Mapping[str, Any]],
    *,
    tab: str = "Tracks",
) -> Tuple[bool, List[Dict[str, Any]], str]:
    """Read back each target row's Drive File ID and confirm exact identity match."""
    rows = [dict(r) for r in (row_updates or []) if int(r.get("row_num") or 0) > 0 and str(r.get("file_id") or "").strip()]
    if not rows:
        return True, [], ""
    range_specs: List[str] = []
    for item in rows:
        r_num = int(item["row_num"])
        drv_col = int(item.get("drive_id_col_0", 14))
        last_col = _col_letter(max([drv_col + 1, 27] + [int(cw["col_index_0"]) + 1 for cw in (item.get("cell_writes") or [])]))
        range_specs.append(f"{tab}!A{r_num}:{last_col}{r_num}")
    try:
        if hasattr(controlled_sheets, "batch_read_values"):
            fetched_all = controlled_sheets.batch_read_values(spreadsheet_id, range_specs)
        elif hasattr(controlled_sheets, "read_values"):
            fetched_all = [controlled_sheets.read_values(spreadsheet_id, rng) for rng in range_specs]
        else:
            return False, [], "service does not expose row identity read-back"
        if not isinstance(fetched_all, list) or len(fetched_all) != len(rows):
            return False, [], "row identity read-back returned unexpected count"
    except Exception as exc:  # noqa: BLE001
        return False, [], f"row identity read-back failed: {type(exc).__name__}: {exc}"[:300]

    mismatches: List[Dict[str, Any]] = []
    for item, fetched in zip(rows, fetched_all):
        r_num = int(item["row_num"])
        fid = str(item["file_id"]).strip()
        drv_col = int(item.get("drive_id_col_0", 14))
        live_r = fetched[0] if isinstance(fetched, list) and fetched and isinstance(fetched[0], list) else (
            fetched if isinstance(fetched, list) and fetched and not isinstance(fetched[0], list) else []
        )
        live_fid = str(live_r[drv_col]).strip() if drv_col < len(live_r) else ""
        if live_fid != fid:
            mismatches.append(
                {
                    "row_num": r_num,
                    "expected_file_id": fid,
                    "found_file_id": live_fid,
                    "reason": "identity_mismatch",
                }
            )
    return len(mismatches) == 0, mismatches, ""


def _reconcile_apply_cells(
    controlled_sheets: Any, spreadsheet_id: str, cells: List[Dict[str, Any]]
) -> Dict[str, Any]:
    """
    Classify what an interrupted apply actually did, without writing anything.

    Uses raw value + raw storage type inspection so type-only repairs and typed numeric BPM writes
    can NEVER be certified ``complete`` by display equality alone.
    """
    has_type_repair = any(bool(c.get("type_only_repair")) for c in cells)
    has_numeric = any(
        str(c.get("value_type") or "") == "number" and str(c.get("after") or "") != ""
        for c in cells
    )
    observed, observed_types, type_supported, err = _read_single_cells_typed(
        controlled_sheets, spreadsheet_id, [c["range"] for c in cells]
    )
    if observed is None:
        if has_type_repair or has_numeric:
            return {"status": "unknown", "detail": err or "raw-type read-back unavailable", "pending_cells": [], "observed": {}}
        observed, err = _read_cells_for_guard(controlled_sheets, spreadsheet_id, cells)
        observed_types = {}
        type_supported = False
    if observed is None:
        return {"status": "unknown", "detail": err or "read-back unavailable", "pending_cells": [], "observed": {}}

    pending: List[Dict[str, Any]] = []
    drifted: List[Dict[str, Any]] = []
    for c in cells:
        rng = c["range"]
        cur = observed.get(rng, "")
        cur_type = observed_types.get(rng, "unknown") if type_supported else "unknown"
        exp_after = str(c["after"])
        exp_before = str(c["before"])
        exp_after_type = str(c.get("value_type") or "")
        exp_before_type = str(c.get("before_value_type") or "string")

        if c.get("type_only_repair"):
            if not type_supported or cur_type in ("", "unknown"):
                drifted.append({"range": rng, "expected": [exp_before, exp_after], "found": cur, "found_type": cur_type, "reason": "raw_type_unavailable"})
            elif cur == exp_after and cur_type == (exp_after_type or "number"):
                continue
            elif cur == exp_before and cur_type == exp_before_type:
                pending.append(c)
            else:
                drifted.append({"range": rng, "expected": [exp_before, exp_after], "found": cur, "found_type": cur_type, "reason": "type_or_value_drift"})
            continue

        if cur == exp_after:
            if exp_after_type == "number" and exp_after != "":
                if not type_supported or cur_type in ("", "unknown"):
                    drifted.append({"range": rng, "expected": exp_after, "expected_type": "number", "found": cur, "found_type": cur_type, "reason": "raw_type_unavailable"})
                    continue
                if cur_type != "number":
                    drifted.append({"range": rng, "expected": exp_after, "expected_type": "number", "found": cur, "found_type": cur_type, "reason": "type_mismatch"})
                    continue
            continue
        if cur == exp_before:
            pending.append(c)
        else:
            drifted.append({"range": rng, "expected": [exp_before, exp_after], "found": cur})
    if drifted:
        return {
            "status": "unknown",
            "detail": f"{len(drifted)} cell(s) changed or failed raw-type verification outside this approval",
            "pending_cells": [],
            "observed": observed,
            "drifted_cells": drifted[:20],
        }
    if not pending:
        return {"status": "complete", "detail": "all approved cells already match", "pending_cells": [], "observed": observed}
    if len(pending) == len(cells):
        return {"status": "pending", "detail": "no approved cell was written yet", "pending_cells": pending, "observed": observed}
    return {
        "status": "partial",
        "detail": f"{len(cells) - len(pending)} cell(s) already written",
        "pending_cells": pending,
        "observed": observed,
    }


def _verify_applied_cells(
    controlled_sheets: Any,
    spreadsheet_id: str,
    cells: List[Dict[str, Any]],
    *,
    row_updates: Optional[Sequence[Mapping[str, Any]]] = None,
    tab: str = "Tracks",
) -> Dict[str, Any]:
    """Before/after verification of every approved cell (single-cell reads + raw type + row identity)."""
    values, types, type_supported, err = _read_single_cells_typed(
        controlled_sheets, spreadsheet_id, [c["range"] for c in cells]
    )
    if values is None:
        return {"status": "unavailable", "error": err, "verified_cells": 0, "mismatched_cells": []}
    mismatched: List[Dict[str, Any]] = []
    type_mismatches: List[Dict[str, Any]] = []
    for c in cells:
        rng = c["range"]
        found_val = values.get(rng, "")
        found_type = types.get(rng, "unknown")
        exp_val = str(c["after"])
        exp_type = str(c.get("value_type") or "")
        val_ok = found_val == exp_val
        is_repair = bool(c.get("type_only_repair"))
        is_numeric = exp_type == "number" and exp_val != ""
        if is_repair or is_numeric:
            type_ok = bool(type_supported) and found_type == (exp_type or "number")
        else:
            type_ok = (
                not type_supported
                or not exp_type
                or exp_val == ""
                or found_type == exp_type
            )
        if not val_ok or not type_ok:
            reason = (
                "value_mismatch"
                if not val_ok
                else ("type_unverified" if (not type_supported or found_type in ("", "unknown")) else "type_mismatch")
            )
            entry = {
                "range": rng,
                "expected": exp_val,
                "found": found_val,
                "expected_type": exp_type or "any",
                "found_type": found_type,
                "reason": reason,
            }
            mismatched.append(entry)
            if val_ok and not type_ok:
                type_mismatches.append(entry)

    identity_verified = True
    identity_mismatches: List[Dict[str, Any]] = []
    if row_updates:
        id_ok, id_mismatches, id_err = _verify_row_identities(
            controlled_sheets, spreadsheet_id, row_updates, tab=tab
        )
        if id_err:
            return {
                "status": "unavailable",
                "error": id_err,
                "verified_cells": 0,
                "mismatched_cells": mismatched[:20],
                "type_verified": bool(type_supported),
                "identity_verified": False,
            }
        if not id_ok:
            identity_verified = False
            identity_mismatches = id_mismatches
            for mm in id_mismatches:
                mismatched.append(
                    {
                        "range": f"{tab}!row:{mm['row_num']}",
                        "expected": mm["expected_file_id"],
                        "found": mm["found_file_id"],
                        "reason": "identity_mismatch",
                    }
                )

    return {
        "status": "verified" if not mismatched else "mismatch",
        "verified_cells": max(0, len(cells) - len(mismatched)),
        "mismatched_count": len(mismatched),
        "mismatched_cells": mismatched[:20],
        "type_verified": bool(type_supported and not any(m.get("reason") == "type_unverified" for m in mismatched)),
        "type_mismatch_count": len(type_mismatches),
        "type_mismatches": type_mismatches[:20],
        "identity_verified": identity_verified,
        "identity_mismatches": identity_mismatches[:20],
    }


def execute_approved_tracks_writes(
    config: Config,
    db: Database,
    controlled_sheets: Any,
    preview_payload: Dict[str, Any],
    confirm_preview_sha256: str,
    backup_dir: Optional[Path] = None,
    max_row_updates: int = PILOT_MAX_ROW_UPDATES,
) -> Dict[str, Any]:
    """
    Execute controlled `Tracks` cell updates ONLY after explicit user approval of `preview_sha256`
    and live optimistic concurrency verification against current `Tracks` row values.

    The durable marker is a lifecycle, not a boolean: `in_progress` is recorded before the remote
    mutation so a crash is reconciled instead of replayed, `applied` keeps the read-back verdict, and
    a verified `rolled_back` releases the content for a *fresh* approval while refusing the consumed one.
    """
    expected_sha = str(preview_payload.get("preview_sha256") or "").strip()
    given_sha = str(confirm_preview_sha256 or "").strip()
    if not expected_sha or given_sha != expected_sha:
        raise PreWriteRefusalError(
            "Refusing live Tracks write: --confirm-sha256 does not match the approved write preview SHA-256."
        )
    if not preview_payload.get("schema_valid"):
        raise PreWriteRefusalError("Refusing live Tracks write: preview schema_valid is False.")
    spreadsheet_id = str(preview_payload.get("spreadsheet_id") or "")
    if spreadsheet_id != config.sheet_id:
        raise PreWriteRefusalError("Refusing live Tracks write: preview spreadsheet_id does not match configured SHEET_ID.")

    row_updates = list(preview_payload.get("proposed_row_updates") or [])
    header_writes = list(preview_payload.get("header_writes") or [])
    recomputed_sha = _compute_preview_sha256(
        spreadsheet_id, row_updates, header_writes, scope=_preview_scope(preview_payload)
    )
    if recomputed_sha != expected_sha:
        raise PreWriteRefusalError("Refusing live Tracks write: preview payload failed integrity SHA-256 verification.")

    metadata_only = bool(preview_payload.get("metadata_only", False))
    if metadata_only:
        if header_writes:
            raise PreWriteRefusalError(
                "Refusing live Tracks write: metadata-only mode forbids header writes or column creation."
            )
        for item in row_updates:
            fc_list = list(item.get("field_changes") or [])
            approved_ranges = set()
            for fc in fc_list:
                fname = str(fc.get("field") or "").strip().lower()
                if fname not in METADATA_ONLY_FIELDS:
                    raise PreWriteRefusalError(
                        f"Refusing live Tracks write: metadata-only mode forbids non-metadata field {fname!r}."
                    )
                if fc.get("range"):
                    approved_ranges.add(str(fc["range"]))
            for cw in item.get("cell_writes") or []:
                rng = str(cw.get("range") or "")
                if not approved_ranges or rng not in approved_ranges:
                    raise PreWriteRefusalError(
                        f"Refusing live Tracks write: metadata-only mode forbids unapproved/audit range {rng!r}."
                    )

    # A scoped preview can only ever write the exact rows and fields it was generated for. There is
    # deliberately no execution-time flag that widens this scope.
    selected_scope = preview_payload.get("selected_file_ids")
    if selected_scope is not None:
        if not isinstance(selected_scope, list):
            raise PreWriteRefusalError("Refusing live Tracks write: selected_file_ids in the preview is malformed.")
        scope_ids = [str(x) for x in selected_scope]
        if len(set(scope_ids)) != len(scope_ids) or any(not x for x in scope_ids):
            raise PreWriteRefusalError("Refusing live Tracks write: selected_file_ids is empty, blank or duplicated.")
        planned_outside_scope = sorted(
            {str(item.get("file_id") or "") for item in row_updates} - set(scope_ids)
        )
        if planned_outside_scope:
            raise PreWriteRefusalError(
                "Refusing live Tracks write: the preview contains row(s) outside its approved --file-id "
                f"scope: {', '.join(planned_outside_scope)}"
            )
    allowed_fields = preview_payload.get("pilot_fields")
    if allowed_fields is not None:
        allowed = {str(f) for f in allowed_fields}
        fields_outside_scope = sorted(
            {
                str(fc.get("field") or "")
                for item in row_updates
                for fc in (item.get("field_changes") or [])
                if str(fc.get("field") or "") not in allowed
            }
        )
        if fields_outside_scope:
            raise PreWriteRefusalError(
                "Refusing live Tracks write: the preview writes field(s) outside its approved pilot scope: "
                f"{', '.join(fields_outside_scope)}"
            )
    if preview_payload.get("fill_only"):
        non_fills = [
            str(fc.get("range") or "")
            for item in row_updates
            for fc in (item.get("field_changes") or [])
            if str(fc.get("category") or "") != "fill" or str(fc.get("before") or "").strip() != ""
        ]
        if non_fills:
            raise PreWriteRefusalError(
                "Refusing live Tracks write: fill_only scope forbids non-fill / populated-cell updates: "
                f"{', '.join(non_fills[:10])}"
            )
    # v2.2.10 hard acoustic retirement: no live write may carry acoustic, mixed or unknown
    # provenance, even outside catalogue-only mode.
    unsafe_provenance_changes = []
    for item in row_updates:
        for fc in (item.get("field_changes") or []):
            # Typed RAW numeric BPM type-only repair preserves the existing Sheet value and only
            # normalizes its cell type; it is an explicit Sheet type repair, not new metadata
            # authority, so it is not blocked by evidence-provenance retirement.
            if fc.get("type_only_repair") is True:
                continue
            prov = [str(p) for p in (fc.get("provenance") or []) if str(p).strip()]
            if fc.get("field") in ("bpm", "key") and is_acoustic_evidence_token(fc.get("provenance_class") or ""):
                unsafe_provenance_changes.append(str(fc.get("range") or ""))
                continue
            if any(is_acoustic_evidence_token(p) for p in prov):
                unsafe_provenance_changes.append(str(fc.get("range") or ""))
                continue
            if classify_provenance(prov).get("hold"):
                unsafe_provenance_changes.append(str(fc.get("range") or ""))
    if unsafe_provenance_changes:
        raise PreWriteRefusalError(
            "Refusing live Tracks write: preview contains acoustic-derived/retired acoustic or "
            f"unknown-provenance field change(s): {', '.join(unsafe_provenance_changes[:10])}"
        )

    if not row_updates:
        return {"manifest_id": "", "rows_updated": 0, "cells_updated": 0, "status": "noop_empty_preview"}

    # Bounded pilot: refuse an over-limit plan rather than writing part of an approved plan.
    row_limit = max(
        1,
        min(
            int(max_row_updates),
            int(preview_payload.get("max_row_updates") or max_row_updates),
            SHEETS_BATCH_HARD_CAP,
        ),
    )
    if len(row_updates) > row_limit:
        raise PreWriteRefusalError(
            f"Refusing live Tracks write: approved preview has {len(row_updates)} rows, limit is {row_limit}."
        )

    all_cells = _apply_cells(row_updates, header_writes)
    approval_id = str(preview_payload.get("approval_id") or "").strip() or f"legacy-{expected_sha[:16]}"
    apply_marker = apply_marker_id(expected_sha)
    record = db.get_rollback_manifest(apply_marker) or {}
    state = apply_record_state(record)
    current_approval = str(record.get("current_approval_id") or "")
    history = list(record.get("history") or [])
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    manifest_id = f"sheets_tracks_{ts}"
    # v2.2.3: a master execution writes several batches within the same second. A timestamp-only
    # manifest id would make batch N overwrite batch N-1, losing its pre-write values and therefore
    # its rollback. Disambiguate with the approved content digest when the id is already taken.
    if (db.get_rollback_manifest(manifest_id) or {}).get("preview_sha256") not in (None, "", expected_sha):
        manifest_id = f"sheets_tracks_{ts}_{expected_sha[:8]}"
    workspace = {"config_dir": str(config.config_dir), "db_path": str(config.db_path)}

    def _save_marker(new_state: str, **extra: Any) -> None:
        nonlocal history
        entry: Dict[str, Any] = {"state": new_state, "utc": _utc_iso(), "approval_id": approval_id}
        if extra.get("note"):
            entry["note"] = str(extra["note"])
        history = (history + [entry])[-_APPLY_HISTORY_LIMIT:]
        payload = {
            "kind": APPLY_MARKER_KIND,
            "state": new_state,
            "preview_sha256": expected_sha,
            "approval_id": approval_id,
            "current_approval_id": approval_id,
            "manifest_id": manifest_id,
            "spreadsheet_id": spreadsheet_id,
            "workspace": workspace,
            "cells": all_cells,
            "history": history,
            "updated_utc": _utc_iso(),
            **extra,
        }
        db.save_rollback_manifest(apply_marker, new_state, payload)

    if state in (APPLY_STATE_ROLLBACK_IN_PROGRESS, APPLY_STATE_ROLLBACK_FAILED, APPLY_STATE_ROLLBACK_PARTIAL):
        raise PreWriteRefusalError(
            f"Refusing live Tracks write: the rollback for this exact content is in state '{state}'. "
            "Finish or reconcile that rollback before applying again."
        )
    if state == APPLY_STATE_ROLLED_BACK_UNVERIFIED:
        raise PreWriteRefusalError(
            "Refusing live Tracks write: this content was rolled back but the rollback could not be verified. "
            "Verify the affected cells manually (or re-run the rollback) before applying again."
        )

    resume_pending: Optional[List[Dict[str, Any]]] = None
    recovered_from = ""

    if state == APPLY_STATE_APPLIED:
        prior_verification = dict(record.get("verification") or {})
        if current_approval == approval_id:
            prior_verification_status = str(prior_verification.get("status") or "")
            already_status = (
                "already_applied_verified"
                if prior_verification_status == "verified"
                else "already_applied_verification_mismatch"
                if prior_verification_status == "mismatch"
                else "already_applied"
            )
            return {
                "manifest_id": str(record.get("manifest_id") or ""),
                "rows_updated": 0,
                "cells_updated": 0,
                "status": already_status,
                "verification": prior_verification,
                "approval_id": approval_id,
                "apply_state": state,
            }
        raise PreWriteRefusalError(
            "Refusing live Tracks write: this exact content was already applied under a different approval "
            f"({current_approval or 'legacy marker'}). A regenerated preview cannot replay it; roll back that "
            "apply first, then approve a fresh preview."
        )

    if state == APPLY_STATE_ROLLED_BACK:
        prior_verification_status = str((record.get("verification") or {}).get("status") or "")
        if prior_verification_status != "verified":
            raise PreWriteRefusalError(
                "Refusing live Tracks write: the rollback of this content was not verified; reconcile the sheet manually."
            )
        if current_approval == approval_id:
            raise PreWriteRefusalError(
                "Refusing live Tracks write: this approval was already applied and rolled back. "
                "Generate a fresh preview (new approval id) and approve it explicitly."
            )
        # A fresh approval of identical content after a verified rollback is a legitimate re-apply.
    elif state == APPLY_STATE_IN_PROGRESS:
        if current_approval != approval_id:
            raise PreWriteRefusalError(
                "Refusing live Tracks write: an earlier attempt for this exact content is unresolved "
                f"({current_approval or 'unknown approval'}). Re-run with that original approval to reconcile it."
            )
        reconciled = _reconcile_apply_cells(controlled_sheets, spreadsheet_id, all_cells)
        if reconciled["status"] == "unknown":
            raise PreWriteRefusalError(
                "Refusing live Tracks write: the earlier attempt cannot be reconciled "
                f"({reconciled['detail']}). Inspect the sheet and roll back that apply before retrying."
            )
        if reconciled["status"] == "complete":
            verification = {
                "status": "verified",
                "verified_cells": len(all_cells),
                "mismatched_count": 0,
                "mismatched_cells": [],
                "recovered": True,
            }
            db.save_rollback_manifest(
                manifest_id,
                "applied",
                {
                    "manifest_id": manifest_id,
                    "kind": "tracks_approved_write",
                    "spreadsheet_id": spreadsheet_id,
                    "preview_sha256": expected_sha,
                    "header_writes": header_writes,
                    "row_updates": row_updates,
                    "live_before_rows": [],
                    "created_utc": _utc_iso(),
                    "apply_marker": apply_marker,
                    "approval_id": approval_id,
                    "verification": verification,
                    "recovered_from_in_progress": True,
                },
            )
            _save_marker(
                APPLY_STATE_APPLIED,
                verification=verification,
                applied_utc=_utc_iso(),
                recovered_from="in_progress",
                note="recovered: the approved cells were already at their approved values",
            )
            return {
                "manifest_id": manifest_id,
                "rows_updated": 0,
                "cells_updated": 0,
                "status": "applied_verified_recovered",
                "verification": verification,
                "approval_id": approval_id,
                "apply_state": APPLY_STATE_APPLIED,
            }
        if reconciled["status"] == "partial":
            resume_pending = list(reconciled["pending_cells"])
            recovered_from = "partial_write"

    pending_ranges = {c["range"] for c in resume_pending} if resume_pending is not None else None

    # Pre-flight optimistic concurrency check: re-fetch every target row live and verify Drive ID +
    # before values. When resuming a partial write, already-written cells must still hold their
    # approved value and are not rewritten.
    live_before_rows: List[Dict[str, Any]] = []
    batch_data: List[Dict[str, Any]] = []

    if header_writes:
        live_h1 = controlled_sheets.read_values(spreadsheet_id, "Tracks!A1:AA1")
        h1_row = live_h1[0] if live_h1 else []
        for hw in header_writes:
            c_idx = int(hw["col_index_0"])
            cur_v = str(h1_row[c_idx]) if c_idx < len(h1_row) else ""
            if pending_ranges is not None and hw["range"] not in pending_ranges:
                if cur_v != str(hw["after"]):
                    raise RuntimeError(
                        f"Pre-flight Drift Detected at {hw['range']}: expected resumed value "
                        f"'{hw['after']}', found '{cur_v}'"
                    )
                continue
            if cur_v and cur_v != hw["before"] and cur_v != hw["after"]:
                raise RuntimeError(f"Pre-flight Drift Detected at {hw['range']}: expected '{hw['before']}', found '{cur_v}'")
            if cur_v == str(hw["after"]):
                continue
            batch_data.append({"range": hw["range"], "values": [[str(hw["after"])]]})

    target_tab = str(preview_payload.get("tab") or "").strip()
    if not target_tab:
        first_rng = next(
            (str(cw.get("range") or "") for it in row_updates for cw in (it.get("cell_writes") or []) if cw.get("range")),
            "",
        )
        target_tab = _extract_range_tab(first_rng, default="Tracks")
    for item in row_updates:
        for cw in item.get("cell_writes") or []:
            rng = str(cw.get("range") or "")
            c_tab = _extract_range_tab(rng, default=target_tab)
            if c_tab != target_tab:
                raise PreWriteRefusalError(
                    f"Refusing live Tracks write: cell range {rng!r} targets tab {c_tab!r}, expected {target_tab!r}."
                )

    has_any_type_repair = bool(preview_payload.get("type_only_repair", False)) or any(
        bool(cw.get("type_only_repair", False))
        for it in row_updates
        for cw in (it.get("cell_writes") or [])
    )
    if has_any_type_repair:
        for item in row_updates:
            fc_by_rng = {str(fc.get("range") or ""): fc for fc in (item.get("field_changes") or [])}
            for cw in item.get("cell_writes") or []:
                if not bool(cw.get("type_only_repair", False)) and not bool(preview_payload.get("type_only_repair", False)):
                    continue
                rng = str(cw.get("range") or "")
                fc = fc_by_rng.get(rng) or {}
                fname = str(cw.get("field") or fc.get("field") or "").strip().lower()
                if fname != "bpm":
                    raise PreWriteRefusalError(
                        f"Refusing type-only repair at {rng}: target field must be 'bpm', got {fname!r}."
                    )
                b_str = str(cw.get("before") or "").strip()
                a_str = str(cw.get("after") or "").strip()
                if not re.fullmatch(r"\d+", b_str) or not re.fullmatch(r"\d+", a_str):
                    raise PreWriteRefusalError(
                        f"Refusing type-only repair at {rng}: before/after BPM must be integer strings ({b_str!r} -> {a_str!r})."
                    )
                if int(b_str) != int(a_str) or not (40 <= int(a_str) <= 350):
                    raise PreWriteRefusalError(
                        f"Refusing type-only repair at {rng}: canonical BPM mismatch or out of range ({b_str!r} -> {a_str!r})."
                    )
        # Enforce durable DB manual locks for BPM before writing
        if db is not None and callable(getattr(db, "get_manual_field_locks", None)):
            fids_to_check = sorted({str(it.get("file_id") or "") for it in row_updates if str(it.get("file_id") or "")})
            try:
                bpm_locks = db.get_manual_field_locks(file_ids=fids_to_check, field_name="bpm")
            except Exception as exc:  # noqa: BLE001
                raise PreWriteRefusalError(
                    f"Refusing type-only repair: could not read manual BPM locks ({type(exc).__name__}: {exc})."
                ) from exc
            if bpm_locks:
                locked_sample = sorted(bpm_locks.keys())[0]
                raise PreWriteRefusalError(
                    f"Refusing type-only repair: BPM field is manually locked for file ID {locked_sample!r}."
                )
        # Enforce protectedRanges directly on the write transport when available
        if callable(getattr(controlled_sheets, "get_spreadsheet_metadata", None)):
            from .sheet_live import _is_protected, _protected_ranges

            prot_ranges, prot_ok, prot_err = _protected_ranges(controlled_sheets, spreadsheet_id, target_tab)
            if not prot_ok:
                raise PreWriteRefusalError(
                    f"Refusing type-only repair: could not verify Sheet protected ranges ({prot_err})."
                )
            for item in row_updates:
                r_num = int(item["row_num"])
                for cw in item.get("cell_writes") or []:
                    if _is_protected(r_num, int(cw["col_index_0"]), prot_ranges):
                        raise PreWriteRefusalError(
                            f"Refusing type-only repair at {cw['range']}: cell is inside a protected range."
                        )

    range_specs: List[str] = []
    for item in row_updates:
        r_num = int(item["row_num"])
        drv_col = int(item.get("drive_id_col_0", 14))
        last_col = _col_letter(max([drv_col + 1, 27] + [int(cw["col_index_0"]) + 1 for cw in item["cell_writes"]]))
        range_specs.append(f"{target_tab}!A{r_num}:{last_col}{r_num}")

    if hasattr(controlled_sheets, "batch_read_values"):
        fetched_all = controlled_sheets.batch_read_values(spreadsheet_id, range_specs)
    else:
        fetched_all = [controlled_sheets.read_values(spreadsheet_id, rng) for rng in range_specs]

    # Authoritative raw cell type pre-flight read when transport exposes userEnteredValue/UNFORMATTED_VALUE
    target_cell_ranges = [str(cw["range"]) for it in row_updates for cw in (it.get("cell_writes") or [])]
    live_typed_vals, live_typed_types, preflight_type_supported, _type_err = _read_single_cells_typed(
        controlled_sheets, spreadsheet_id, target_cell_ranges
    )
    if live_typed_vals is None:
        live_typed_types = {}
        preflight_type_supported = False
    live_before_types: Dict[str, str] = {}
    live_before_raw_values: Dict[str, str] = {}

    for item, fetched in zip(row_updates, fetched_all):
        r_num = int(item["row_num"])
        fid = str(item["file_id"])
        drv_col = int(item.get("drive_id_col_0", 14))
        live_r = fetched[0] if fetched else []
        live_fid = str(live_r[drv_col]).strip() if drv_col < len(live_r) else ""
        if live_fid != fid:
            raise PreWriteRefusalError(
                f"Pre-flight Drift Detected on {target_tab} row {r_num}: expected Drive ID '{fid}', found '{live_fid}'. Aborting."
            )
        fc_by_range = {str(fc.get("range") or ""): fc for fc in (item.get("field_changes") or [])}
        for cw in item["cell_writes"]:
            c_idx = int(cw["col_index_0"])
            rng = str(cw["range"])
            cur_raw = live_r[c_idx] if c_idx < len(live_r) else ""
            cur_cell, fallback_type = _classify_raw_cell_value(cur_raw)
            cur_type = live_typed_types.get(rng, "unknown") if preflight_type_supported else (
                "empty" if cur_cell == "" else fallback_type
            )
            cur_typed_val = live_typed_vals.get(rng, cur_cell) if (preflight_type_supported and live_typed_vals is not None) else cur_cell
            live_before_types[rng] = cur_type or ("empty" if cur_cell == "" else "unknown")
            live_before_raw_values[rng] = str(cur_typed_val)
            fc = fc_by_range.get(rng) or {}
            fc_field = str(cw.get("field") or fc.get("field") or "")
            expected_type = str(cw.get("value_type") or "")
            is_type_repair = bool(cw.get("type_only_repair", False))

            if preflight_type_supported and cur_type == "formula":
                raise PreWriteRefusalError(
                    f"Refusing live Tracks write at {rng}: target cell holds a formula ({cur_typed_val!r})."
                )

            if is_type_repair:
                if not preflight_type_supported or live_typed_vals is None or cur_type in ("", "unknown"):
                    raise PreWriteRefusalError(
                        f"Refusing type-only repair at {rng}: raw userEnteredValue type is unavailable ({_type_err or cur_type})."
                    )
                exp_before_raw = str(cw["before"])
                exp_after_int = int(str(cw["after"]).strip())
                if cur_type == (expected_type or "number"):
                    # Already stored as numeric: skip ONLY if exact integer equals canonical BPM; otherwise abort!
                    if re.fullmatch(r"\d+", str(cur_typed_val).strip()) and int(str(cur_typed_val).strip()) == exp_after_int:
                        continue
                    raise PreWriteRefusalError(
                        f"Pre-flight Drift Detected at {rng}: numeric cell value '{cur_typed_val}' does not match canonical BPM '{exp_after_int}'. Aborting."
                    )
                if cur_type != str(cw.get("before_value_type") or "string"):
                    raise PreWriteRefusalError(
                        f"Pre-flight Type Drift Detected at {rng}: expected raw type "
                        f"'{cw.get('before_value_type') or 'string'}', found '{cur_type}'. Aborting."
                    )
                if str(cur_typed_val) != exp_before_raw:
                    raise PreWriteRefusalError(
                        f"Pre-flight Drift Detected at {rng}: type-only repair requires exact raw string "
                        f"{exp_before_raw!r}, found {cur_typed_val!r}. Aborting."
                    )
                serialized = serialize_cell_value(
                    cw["after"], field=fc_field, value_type=expected_type or "number"
                )
                batch_data.append({"range": rng, "values": [[serialized]]})
                continue

            if pending_ranges is not None and rng not in pending_ranges:
                if cur_cell != str(cw["after"]):
                    raise PreWriteRefusalError(
                        f"Pre-flight Drift Detected at {rng}: expected resumed value "
                        f"'{cw['after']}', found '{cur_cell}'"
                    )
                continue
            if cur_cell != str(cw["before"]):
                if cur_cell == str(cw["after"]) and (
                    not expected_type
                    or (expected_type != "number" and not preflight_type_supported)
                    or (preflight_type_supported and cur_type == expected_type)
                ):
                    continue
                raise PreWriteRefusalError(
                    f"Pre-flight Drift Detected at {rng}: expected '{cw['before']}', found '{cur_cell}'. Aborting."
                )
            serialized = serialize_cell_value(cw["after"], field=fc_field, value_type=expected_type)
            batch_data.append({"range": rng, "values": [[serialized]]})
        live_before_rows.append({"row_num": r_num, "file_id": fid, "values": live_r})

    b_dir = backup_dir or (config.config_dir / "sheets_write_backups")
    b_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(b_dir, stat.S_IRWXU)
    except OSError:
        pass
    backup_file = b_dir / f"{manifest_id}.json"
    manifest_payload = {
        "manifest_id": manifest_id,
        "kind": "tracks_approved_write",
        "spreadsheet_id": spreadsheet_id,
        "tab": target_tab,
        "preview_sha256": expected_sha,
        "approval_id": approval_id,
        "apply_marker": apply_marker,
        "header_writes": header_writes,
        "row_updates": row_updates,
        "live_before_rows": live_before_rows,
        "live_before_types": live_before_types,
        "live_before_raw_values": live_before_raw_values,
        "created_utc": _utc_iso(),
    }
    backup_file.write_text(json.dumps(manifest_payload, indent=2, ensure_ascii=False), encoding="utf-8")
    try:
        os.chmod(backup_file, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    db.save_rollback_manifest(manifest_id, "pre_write_ready", {**manifest_payload, "backup_file": str(backup_file)})

    max_col_1_based = max(
        [int(hw["col_index_0"]) + 1 for hw in header_writes]
        + [int(cw["col_index_0"]) + 1 for it in row_updates for cw in it["cell_writes"]],
        default=16,
    )
    prior_col_count = None
    if not metadata_only and hasattr(controlled_sheets, "ensure_tab_min_columns") and max_col_1_based > 16:
        prior_col_count = controlled_sheets.ensure_tab_min_columns(spreadsheet_id, target_tab, max_col_1_based)
        if prior_col_count is not None:
            manifest_payload["prior_column_count"] = prior_col_count

    # Intent is durable before the remote mutation: a crash after this point is reconciled from the
    # cells themselves instead of replaying the approval.
    _save_marker(
        APPLY_STATE_IN_PROGRESS,
        started_utc=_utc_iso(),
        pending_cell_count=len(batch_data),
        recovered_from=recovered_from or None,
    )
    if batch_data:
        controlled_sheets.batch_write_values_raw(spreadsheet_id, batch_data)

    verification = _verify_applied_cells(
        controlled_sheets,
        spreadsheet_id,
        all_cells,
        row_updates=row_updates,
        tab=target_tab,
    )
    apply_status = (
        "applied_verified"
        if verification.get("status") == "verified"
        else "applied_verification_mismatch"
        if verification.get("status") == "mismatch"
        else "applied"
    )
    if recovered_from == "partial_write" and apply_status == "applied_verified":
        apply_status = "applied_verified_recovered_partial"

    db.save_rollback_manifest(
        manifest_id, "applied", {**manifest_payload, "backup_file": str(backup_file), "verification": verification}
    )
    _save_marker(
        APPLY_STATE_APPLIED,
        verification=verification,
        applied_utc=_utc_iso(),
        recovered_from=recovered_from or None,
    )

    return {
        "manifest_id": manifest_id,
        "rows_updated": len(row_updates),
        "cells_updated": len(batch_data),
        "backup_file": str(backup_file),
        "status": apply_status,
        "verification": verification,
        "approval_id": approval_id,
        "apply_state": APPLY_STATE_APPLIED,
    }


def rollback_sheets_manifest(
    config: Config,
    db: Database,
    controlled_sheets: Any,
    manifest_id: str,
    allow_manual_edit_overwrite: bool = False,
) -> Dict[str, Any]:
    """
    Deterministically restore pre-write Google Sheets cells from a saved `rollback_manifests` entry.

    The rollback is verified and recorded in the same marker lifecycle as the apply. Cells that a human
    edited after the apply are never overwritten unless the caller explicitly accepts that; an
    unverifiable rollback is reported as unverified rather than success.
    """
    manifest = db.get_rollback_manifest(manifest_id)
    if not manifest:
        raise RuntimeError(f"Rollback manifest '{manifest_id}' not found in database.")
    spreadsheet_id = manifest["spreadsheet_id"]
    kind = manifest.get("kind", "")

    if kind == "artist_rules_tab_sync":
        tab_name = manifest["tab_name"]
        before_vals = manifest.get("before_values") or []
        after_vals = manifest.get("after_values") or []
        max_rows = max(len(before_vals), len(after_vals), 1)
        max_cols = len(ARTIST_RULES_HEADERS)
        restored: List[List[str]] = []
        for r_i in range(max_rows):
            if r_i < len(before_vals):
                row = list(before_vals[r_i]) + [""] * max(0, max_cols - len(before_vals[r_i]))
                restored.append(row[:max_cols])
            else:
                restored.append([""] * max_cols)
        end_col = _col_letter(max_cols)
        controlled_sheets.write_values_raw(spreadsheet_id, f"'{tab_name}'!A1:{end_col}{max_rows}", restored)
        db.save_rollback_manifest(manifest_id, "rolled_back", manifest)
        return {
            "manifest_id": manifest_id,
            "kind": kind,
            "status": "rolled_back",
            "state": APPLY_STATE_ROLLED_BACK,
            "rows_restored": max_rows,
        }

    if kind == "tracks_approved_write":
        preview_sha = str(manifest.get("preview_sha256") or "")
        apply_marker = str(manifest.get("apply_marker") or "").strip() or apply_marker_id(preview_sha)
        record = db.get_rollback_manifest(apply_marker) or {}
        state = apply_record_state(record)
        approval_id = str(record.get("current_approval_id") or manifest.get("approval_id") or "")
        history = list(record.get("history") or [])
        cells = _apply_cells(manifest.get("row_updates") or [], manifest.get("header_writes") or [])
        if not cells:
            return {"manifest_id": manifest_id, "kind": kind, "status": "noop_no_cells"}

        prior_verification = dict(record.get("verification") or {})
        if state == APPLY_STATE_ROLLED_BACK and str(prior_verification.get("status") or "") == "verified":
            return {
                "manifest_id": manifest_id,
                "kind": kind,
                "status": "already_rolled_back",
                "state": state,
                "cells_restored": 0,
                "verification": prior_verification,
            }

        def _save_marker(new_state: str, **extra: Any) -> None:
            nonlocal history
            history = (history + [{"state": new_state, "utc": _utc_iso(), "approval_id": approval_id}])[
                -_APPLY_HISTORY_LIMIT:
            ]
            payload = {
                "kind": APPLY_MARKER_KIND,
                "state": new_state,
                "preview_sha256": preview_sha,
                "approval_id": approval_id,
                "current_approval_id": approval_id,
                "manifest_id": str(record.get("manifest_id") or manifest_id),
                "spreadsheet_id": spreadsheet_id,
                "workspace": record.get("workspace")
                or {"config_dir": str(config.config_dir), "db_path": str(config.db_path)},
                "cells": cells,
                "history": history,
                "updated_utc": _utc_iso(),
                **extra,
            }
            db.save_rollback_manifest(apply_marker, new_state, payload)

        current, read_err = _read_cells_for_guard(controlled_sheets, spreadsheet_id, cells)
        if current is None:
            raise RuntimeError(
                "Refusing Sheets rollback: the current cell values cannot be read, so intervening manual "
                f"edits cannot be ruled out ({read_err}). Nothing was written."
            )
        manifest_rows = list(manifest.get("row_updates") or [])
        rb_tab = str(manifest.get("tab") or "").strip() or _extract_range_tab(cells[0]["range"], default="Tracks")
        if manifest_rows:
            id_ok, id_mismatches, id_err = _verify_row_identities(
                controlled_sheets, spreadsheet_id, manifest_rows, tab=rb_tab
            )
            if id_err:
                raise RuntimeError(
                    f"Refusing Sheets rollback: row Drive File IDs could not be verified ({id_err}). Nothing was written."
                )
            if not id_ok:
                mm = id_mismatches[0]
                raise RuntimeError(
                    f"Refusing Sheets rollback: Drive File ID mismatch on {rb_tab} row {mm['row_num']} "
                    f"(expected {mm['expected_file_id']!r}, found {mm['found_file_id']!r}). Nothing was written."
                )

        rb_typed_vals, current_types, rb_type_supported, rb_type_err = _read_single_cells_typed(
            controlled_sheets, spreadsheet_id, [c["range"] for c in cells]
        )
        has_type_repair = any(bool(c.get("type_only_repair")) for c in cells)
        if has_type_repair and (not rb_type_supported or rb_typed_vals is None):
            raise RuntimeError(
                "Refusing Sheets rollback: raw cell storage types cannot be read for type-only repair "
                f"({rb_type_err or 'transport lacks raw type inspection'}). Nothing was written."
            )
        saved_before_types = dict(manifest.get("live_before_types") or {})
        saved_before_raw_values = dict(manifest.get("live_before_raw_values") or {})

        to_restore: List[Dict[str, Any]] = []
        already_restored: List[str] = []
        manual_edits: List[Dict[str, Any]] = []
        for c in cells:
            rng = c["range"]
            cur = current.get(rng, "")
            cur_raw = rb_typed_vals.get(rng, cur) if (rb_type_supported and rb_typed_vals is not None) else cur
            cur_type = current_types.get(rng, "unknown") if rb_type_supported else "unknown"
            orig_raw_val = str(saved_before_raw_values.get(rng, c["before"]))
            orig_type = str(
                saved_before_types.get(rng)
                or c.get("before_value_type")
                or ("empty" if orig_raw_val == "" else "string")
            )
            if c.get("type_only_repair"):
                exp_after_type = str(c.get("value_type") or "number")
                if cur_type == orig_type and cur_raw == orig_raw_val:
                    already_restored.append(rng)
                elif cur_type == exp_after_type and cur_raw == str(c["after"]):
                    to_restore.append({**c, "_restore_type": orig_type, "_restore_raw_value": orig_raw_val})
                else:
                    manual_edits.append({
                        "range": rng,
                        "current": cur_raw,
                        "current_type": cur_type,
                        "applied_value": str(c["after"]),
                        "applied_type": exp_after_type,
                        "pre_write_value": orig_raw_val,
                        "pre_write_type": orig_type,
                    })
                continue
            if cur == str(c["before"]):
                already_restored.append(rng)
            elif cur == str(c["after"]):
                to_restore.append({**c, "_restore_type": orig_type, "_restore_raw_value": orig_raw_val})
            else:
                manual_edits.append({
                    "range": rng,
                    "current": cur,
                    "applied_value": str(c["after"]),
                    "pre_write_value": orig_raw_val,
                    "pre_write_type": orig_type,
                })

        if manual_edits and not allow_manual_edit_overwrite:
            raise RuntimeError(
                f"Refusing Sheets rollback: {len(manual_edits)} cell(s) were edited after the apply "
                f"(for example {manual_edits[0]['range']}: {manual_edits[0]['current']!r}). "
                "Review those edits; if they should be discarded, re-run with "
                "--accept-manual-edit-overwrite. Nothing was written."
            )

        def _restore_payload(val: str, restore_type: str, field_name: str) -> Any:
            if val == "" or restore_type == "empty":
                return ""
            if restore_type == "number":
                try:
                    fv = float(val)
                    return int(fv) if fv.is_integer() else fv
                except ValueError:
                    return str(val)
            return str(val)

        batch_restore = [
            {
                "range": c["range"],
                "values": [[_restore_payload(str(c.get("_restore_raw_value", c["before"])), str(c.get("_restore_type") or "string"), str(c.get("field") or ""))]],
            }
            for c in to_restore
        ] + [
            {
                "range": m["range"],
                "values": [[_restore_payload(str(m["pre_write_value"]), str(m.get("pre_write_type") or "string"), "")]],
            }
            for m in manual_edits
        ]

        _save_marker(
            APPLY_STATE_ROLLBACK_IN_PROGRESS,
            started_utc=_utc_iso(),
            rolling_back_from=state or "unknown",
        )
        try:
            if batch_restore:
                controlled_sheets.batch_write_values_raw(spreadsheet_id, batch_restore)
        except Exception as exc:
            error = config.redact(exc)
            _save_marker(APPLY_STATE_ROLLBACK_FAILED, rollback_error=error)
            db.save_rollback_manifest(manifest_id, "rollback_failed", {**manifest, "rollback_error": error})
            raise RuntimeError(f"Sheets rollback failed while restoring cells: {error}") from exc

        restored_values, restored_types, rb_verify_type_ok, verify_err = _read_single_cells_typed(
            controlled_sheets, spreadsheet_id, [c["range"] for c in cells]
        )
        if restored_values is None and not has_type_repair:
            restored_values, verify_err = _read_cells_for_guard(controlled_sheets, spreadsheet_id, cells)
            restored_types = {}
            rb_verify_type_ok = False
        if restored_values is None:
            verification = {
                "status": "unavailable",
                "error": verify_err,
                "verified_cells": 0,
                "mismatched_cells": [],
                "type_verified": False,
            }
            _save_marker(APPLY_STATE_ROLLED_BACK_UNVERIFIED, verification=verification, rolled_back_utc=_utc_iso())
            db.save_rollback_manifest(manifest_id, "rolled_back_unverified", {**manifest, "verification": verification})
            return {
                "manifest_id": manifest_id,
                "kind": kind,
                "status": "rolled_back_unverified",
                "state": APPLY_STATE_ROLLED_BACK_UNVERIFIED,
                "cells_restored": len(batch_restore),
                "verification": verification,
                "note": "Cells were restored but could not be read back; verify them manually before re-applying.",
            }

        mismatched: List[Dict[str, Any]] = []
        type_mismatches: List[Dict[str, Any]] = []
        for c in cells:
            rng = c["range"]
            orig_raw_val = str(saved_before_raw_values.get(rng, c["before"]))
            orig_type = str(
                saved_before_types.get(rng)
                or c.get("before_value_type")
                or ("empty" if orig_raw_val == "" else "string")
            )
            found_val = restored_values.get(rng, "")
            found_type = restored_types.get(rng, "unknown") if rb_verify_type_ok else "unknown"
            val_ok = found_val == orig_raw_val
            if c.get("type_only_repair"):
                type_ok = bool(rb_verify_type_ok) and found_type == orig_type
            elif orig_type in ("string", "number", "empty") and rb_verify_type_ok:
                type_ok = found_type == orig_type
            else:
                type_ok = True
            if not val_ok or not type_ok:
                reason = (
                    "value_mismatch"
                    if not val_ok
                    else ("type_unverified" if (not rb_verify_type_ok or found_type in ("", "unknown")) else "type_mismatch")
                )
                entry = {
                    "range": rng,
                    "expected": orig_raw_val,
                    "found": found_val,
                    "expected_type": orig_type,
                    "found_type": found_type,
                    "reason": reason,
                }
                mismatched.append(entry)
                if val_ok and not type_ok:
                    type_mismatches.append(entry)

        if manifest_rows:
            rb_id_ok, rb_id_mismatches, rb_id_err = _verify_row_identities(
                controlled_sheets, spreadsheet_id, manifest_rows, tab=rb_tab
            )
            if rb_id_err:
                verification = {
                    "status": "unavailable",
                    "error": rb_id_err,
                    "verified_cells": 0,
                    "mismatched_cells": mismatched[:20],
                    "type_verified": False,
                }
                _save_marker(APPLY_STATE_ROLLED_BACK_UNVERIFIED, verification=verification, rolled_back_utc=_utc_iso())
                db.save_rollback_manifest(manifest_id, "rolled_back_unverified", {**manifest, "verification": verification})
                return {
                    "manifest_id": manifest_id,
                    "kind": kind,
                    "status": "rolled_back_unverified",
                    "state": APPLY_STATE_ROLLED_BACK_UNVERIFIED,
                    "cells_restored": len(batch_restore),
                    "verification": verification,
                }
            if not rb_id_ok:
                for mm in rb_id_mismatches:
                    mismatched.append(
                        {
                            "range": f"{rb_tab}!row:{mm['row_num']}",
                            "expected": mm["expected_file_id"],
                            "found": mm["found_file_id"],
                            "reason": "identity_mismatch",
                        }
                    )

        verification = {
            "status": "verified" if not mismatched else "mismatch",
            "verified_cells": max(0, len(cells) - len(mismatched)),
            "mismatched_count": len(mismatched),
            "mismatched_cells": mismatched[:20],
            "type_verified": bool(rb_verify_type_ok and not type_mismatches and not any(m.get("reason") == "type_unverified" for m in mismatched)),
            "type_mismatch_count": len(type_mismatches),
            "type_mismatches": type_mismatches[:20],
        }
        if mismatched:
            _save_marker(APPLY_STATE_ROLLBACK_PARTIAL, verification=verification)
            db.save_rollback_manifest(manifest_id, "rollback_partial", {**manifest, "verification": verification})
            return {
                "manifest_id": manifest_id,
                "kind": kind,
                "status": "rolled_back_verification_mismatch",
                "state": APPLY_STATE_ROLLBACK_PARTIAL,
                "cells_restored": len(batch_restore),
                "verification": verification,
            }

        _save_marker(
            APPLY_STATE_ROLLED_BACK,
            verification=verification,
            rolled_back_utc=_utc_iso(),
            rollback_verified=True,
        )
        db.save_rollback_manifest(manifest_id, "rolled_back", {**manifest, "verification": verification})
        return {
            "manifest_id": manifest_id,
            "kind": kind,
            "status": "rolled_back",
            "state": APPLY_STATE_ROLLED_BACK,
            "cells_restored": len(batch_restore),
            "cells_already_restored": len(already_restored),
            "verification": verification,
        }

    raise RuntimeError(f"Unsupported rollback manifest kind: {kind}")
