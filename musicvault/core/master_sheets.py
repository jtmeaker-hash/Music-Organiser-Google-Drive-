"""v2.2.3 master Google Sheets execution: one whole-library preview, one approval, 50-row batches.

The v2.2.2 pilot could plan and write at most 50 rows per approval. A full library with ~722
eligible rows therefore needed roughly fifteen separate previews, approvals and journals, and the
operator could never see or approve the whole write set at once.

This module adds the missing master layer:

* one immutable whole-library preview (``build_tracks_write_preview(..., master_preview=True)``);
* one digest-bound approval over every approved row, field and cell;
* automatic internal batches of at most 50 rows (the existing executor's own cap is unchanged);
* exact Drive-ID reconciliation and before/after values for every cell;
* live drift and lock checks immediately before each batch (the existing pre-flight guard);
* one rollback manifest per batch (written by the existing executor) plus a master journal;
* read-back verification, resumable execution, no duplicate writes on resume;
* accurate partial-success reporting that never counts review-cell writes as metadata recovered.

No new Sheet writer exists: every mutation goes through
:func:`musicvault.core.sheets_sync.execute_approved_tracks_writes`.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from ..config import Config
from ..db import Database
from .acoustic_retirement import (
    ACOUSTIC_RETIREMENT_VERSION,
    classify_provenance,
    describe_retirement,
    is_acoustic_evidence_token,
)
from .master_plan import (
    MASTER_SHEETS_JOURNAL_KIND,
    MASTER_SHEETS_ROLLBACK_KIND,
    MasterProgress,
    canonical_digest,
    chunked,
    item_records,
    load_journal,
    master_execution_lock,
    master_manifest_id,
    merge_item_states,
    refused_duplicate,
    save_journal,
    select_resumable,
    summarize_items,
    utc_iso,
)
from .sheets_sync import (
    FIELDS,
    SHEETS_BATCH_HARD_CAP,
    build_tracks_write_preview,
    execute_approved_tracks_writes,
    rollback_sheets_manifest,
    serialize_cell_value,
)

MASTER_SHEET_PLAN_KIND = "sheets_master_write_plan"
MASTER_SHEET_PLAN_LEGACY_VERSION = 1
MASTER_SHEET_PLAN_VERSION = 3

# Operator-facing field selections. ``parent_genre`` maps to the Sheet's ``genre`` column; review
# cells (Q:AA) are supporting writes and are never counted as recovered metadata.
FIELD_SELECTIONS: Dict[str, List[str]] = {
    "bpm": ["bpm"],
    "key": ["key"],
    "parent_genre": ["genre"],
    "subgenre": ["subgenre"],
    "core": ["bpm", "key", "genre", "subgenre"],
    "all": list(FIELDS),
}
VALID_FIELD_SELECTIONS = tuple(FIELD_SELECTIONS)


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def resolve_field_selection(selection: Any) -> Dict[str, Any]:
    """Map ``bpm``, ``key``, ``parent_genre``, ``subgenre``, a combination or ``all`` to fields."""
    if isinstance(selection, str):
        raw = [part.strip().lower() for part in selection.split(",") if part.strip()]
    else:
        raw = [str(part).strip().lower() for part in (selection or []) if str(part).strip()]
    if not raw:
        raw = ["all"]
    fields: List[str] = []
    labels: List[str] = []
    for token in raw:
        if token in FIELD_SELECTIONS:
            labels.append(token)
            for field in FIELD_SELECTIONS[token]:
                if field not in fields:
                    fields.append(field)
        elif token in FIELDS:
            labels.append(token)
            if token not in fields:
                fields.append(token)
        else:
            raise ValueError(
                f"Unsupported field selection '{token}'. Use {', '.join(VALID_FIELD_SELECTIONS)} "
                f"or a comma-separated subset of {', '.join(FIELDS)}."
            )
    ordered = [field for field in FIELDS if field in fields]
    return {
        "requested": labels,
        "writable_fields": ordered,
        "label": "all" if set(ordered) == set(FIELDS) else ",".join(labels),
    }


def _row_canonical(
    row: Mapping[str, Any], *, plan_version: int = MASTER_SHEET_PLAN_VERSION
) -> Dict[str, Any]:
    typed = int(plan_version or 0) >= MASTER_SHEET_PLAN_VERSION
    if not typed:
        return {
            "file_id": str(row.get("file_id") or ""),
            "row_num": int(row.get("row_num") or 0),
            "track_name": str(row.get("track_name") or ""),
            "fields": sorted(
                (
                    {
                        "field": str(change.get("field") or ""),
                        "range": str(change.get("range") or ""),
                        "before": str(change.get("before") or ""),
                        "after": str(change.get("after") or ""),
                        "confidence": str(change.get("confidence") or ""),
                        "decision_state": str(change.get("decision_state") or ""),
                        "provenance": sorted(str(p) for p in (change.get("provenance") or [])),
                    }
                    for change in (row.get("field_changes") or [])
                ),
                key=lambda c: (c["field"], c["range"]),
            ),
            "cells": sorted(
                (
                    {
                        "range": str(cell.get("range") or ""),
                        "before": str(cell.get("before") or ""),
                        "after": str(cell.get("after") or ""),
                    }
                    for cell in (row.get("cell_writes") or [])
                ),
                key=lambda c: c["range"],
            ),
        }
    return {
        "file_id": str(row.get("file_id") or ""),
        "row_num": int(row.get("row_num") or 0),
        "track_name": str(row.get("track_name") or ""),
        "fields": sorted(
            (
                {
                    "field": str(change.get("field") or ""),
                    "range": str(change.get("range") or ""),
                    "before": str(change.get("before") or ""),
                    "after": str(change.get("after") or ""),
                    "value_type": str(change.get("value_type") or ""),
                    "before_value_type": str(change.get("before_value_type") or ""),
                    "type_only_repair": bool(change.get("type_only_repair", False)),
                    "confidence": str(change.get("confidence") or ""),
                    "decision_state": str(change.get("decision_state") or ""),
                    "provenance": sorted(str(p) for p in (change.get("provenance") or [])),
                }
                for change in (row.get("field_changes") or [])
            ),
            key=lambda c: (c["field"], c["range"]),
        ),
        "cells": sorted(
            (
                {
                    "range": str(cell.get("range") or ""),
                    "field": str(cell.get("field") or ""),
                    "before": str(cell.get("before") or ""),
                    "after": str(cell.get("after") or ""),
                    "value_type": str(cell.get("value_type") or ""),
                    "before_value_type": str(cell.get("before_value_type") or ""),
                    "type_only_repair": bool(cell.get("type_only_repair", False)),
                }
                for cell in (row.get("cell_writes") or [])
            ),
            key=lambda c: c["range"],
        ),
    }


def compute_master_sheet_sha256(plan: Mapping[str, Any]) -> str:
    version = int(plan.get("plan_version") or 0)
    payload: Dict[str, Any] = {
        "plan_version": version,
        "spreadsheet_id": str(plan.get("spreadsheet_id") or ""),
        "writable_fields": list(plan.get("writable_fields") or []),
        "preview_sha256": str(plan.get("preview_sha256") or ""),
        "rows": [_row_canonical(row, plan_version=version) for row in (plan.get("rows") or [])],
    }
    if plan.get("acoustic_retired"):
        payload["acoustic_retired"] = True
        payload["acoustic_retirement_version"] = str(plan.get("acoustic_retirement_version") or "")
    if version >= MASTER_SHEET_PLAN_VERSION:
        payload["plan_format"] = str(plan.get("plan_format") or "typed_v2")
        payload["value_input_option"] = str(plan.get("value_input_option") or "RAW")
        if plan.get("selected_file_ids") is not None:
            payload["selected_file_ids"] = sorted(str(x) for x in (plan.get("selected_file_ids") or []))
    return canonical_digest(MASTER_SHEET_PLAN_KIND, payload)


def build_master_sheet_plan(
    db: Database,
    config: Config,
    sheet_index: Any,
    *,
    fields: Any = "all",
    file_ids: Optional[Sequence[str]] = None,
    artist_rules: Optional[Iterable[Any]] = None,
    raw_rows_by_num: Optional[Dict[int, List[str]]] = None,
    raw_cell_types_by_range: Optional[Mapping[str, Mapping[str, Any]]] = None,
    protected_ranges: Optional[Sequence[Mapping[str, Any]]] = None,
    catalogue_only: bool = False,
    progress: Optional[Any] = None,
) -> Dict[str, Any]:
    """Build the single read-only whole-library (or exact-ID scoped) Sheet write preview. Zero cloud writes."""
    selection = resolve_field_selection(fields)
    total_rows = len(getattr(sheet_index, "unique_rows_by_id", {}) or {})
    selected_ids = [str(x).strip() for x in file_ids] if file_ids is not None else None
    preview = build_tracks_write_preview(
        db=db,
        config=config,
        sheet_index=sheet_index,
        artist_rules=artist_rules,
        raw_rows_by_num=raw_rows_by_num,
        max_row_updates=max(1, total_rows),
        file_ids=selected_ids,
        writable_fields=selection["writable_fields"],
        catalogue_only=bool(catalogue_only),
        master_preview=True,
        progress=progress,
        raw_cell_types_by_range=raw_cell_types_by_range,
        protected_ranges=protected_ranges,
    )
    rows: List[Dict[str, Any]] = []
    field_counts: Dict[str, int] = {field: 0 for field in FIELDS}
    type_only_repair_writes = 0
    new_metadata_field_writes = 0
    review_cells = 0
    for row in preview.get("proposed_row_updates") or []:
        compact = {
            "row_num": int(row.get("row_num") or 0),
            "file_id": str(row.get("file_id") or ""),
            "track_name": str(row.get("track_name") or ""),
            "field_changes": [dict(change) for change in row.get("field_changes") or []],
            "cell_writes": [dict(cell) for cell in row.get("cell_writes") or []],
            "review_star": str(row.get("review_star") or ""),
            "review_reasons": str(row.get("review_reasons") or ""),
        }
        rows.append(compact)
        for change in compact["field_changes"]:
            field = str(change.get("field") or "")
            if change.get("type_only_repair"):
                type_only_repair_writes += 1
            else:
                new_metadata_field_writes += 1
                field_counts[field] = field_counts.get(field, 0) + 1
        review_cells += max(
            0, len(compact["cell_writes"]) - len(compact["field_changes"])
        )
    summary = dict(preview.get("summary") or {})
    plan: Dict[str, Any] = {
        "plan_version": MASTER_SHEET_PLAN_VERSION,
        "plan_format": "typed_v3_retired_acoustic",
        "acoustic_retired": True,
        "acoustic_retirement_version": ACOUSTIC_RETIREMENT_VERSION,
        "acoustic_retirement": describe_retirement(),
        "typed_bpm_contract": True,
        "value_input_option": "RAW",
        "kind": MASTER_SHEET_PLAN_KIND,
        "mode": "sheets_master_write_plan",
        "execution_mode": "master",
        "created_utc": _utc_iso(),
        "spreadsheet_id": str(preview.get("spreadsheet_id") or config.sheet_id),
        "schema_valid": bool(preview.get("schema_valid")),
        "schema_error": str(preview.get("schema_error") or ""),
        "field_selection": selection["label"],
        "requested_fields": selection["requested"],
        "writable_fields": selection["writable_fields"],
        "selected_file_ids": selected_ids,
        "catalogue_only": bool(catalogue_only),
        "preview_sha256": str(preview.get("preview_sha256") or ""),
        "rows": rows,
        "row_count": len(rows),
        "cell_count": sum(len(row["cell_writes"]) for row in rows),
        "metadata_field_writes": new_metadata_field_writes,
        "type_only_repair_writes": type_only_repair_writes,
        "bpm_type_only_repairs": list(preview.get("bpm_type_only_repairs") or []),
        "review_cell_writes": review_cells,
        "field_counts": field_counts,
        "summary": summary,
        "holds": {
            "terms_held_candidates": preview.get("terms_held_candidates") or [],
            "terms_held_fields": int(summary.get("terms_held_fields_held", 0) or 0),
            "terms_held_by_field": summary.get("terms_held_by_field") or {},
            "terms_held_hdrr_fields": int(summary.get("terms_held_hdrr_fields", 0) or 0),
            "discrepancies_held_for_review": preview.get("discrepancies_held_for_review") or [],
            "low_or_conflict_held_sample": preview.get("low_or_conflict_held_sample") or [],
            "held_by_field": summary.get("held_by_field") or {},
        },
        "outcomes": {
            "field_contract_version": str(summary.get("field_contract_version") or ""),
            "existing_metadata_transferred": int(summary.get("existing_metadata_transferred") or 0),
            "newly_resolved_metadata": int(summary.get("newly_resolved_metadata") or 0),
            "confidence_upgrades": int(summary.get("confidence_upgrades") or 0),
            "corrections": int(summary.get("corrections") or 0),
            "supporting_review_cells": int(summary.get("supporting_review_cells") or 0),
            "authority_held_fields": int(summary.get("authority_held_fields") or 0),
            "authority_held_by_reason": dict(summary.get("authority_held_by_reason") or {}),
            "authority_held_by_field": dict(summary.get("authority_held_by_field") or {}),
            "field_outcomes": dict(summary.get("field_outcomes") or {}),
            "field_plans": dict(summary.get("field_plans") or {}),
            "durable_decisions_transferred": int(summary.get("durable_decisions_transferred") or 0),
            "authority_complete": bool(summary.get("authority_complete", True)),
            "authority_lookup_errors": list(summary.get("authority_lookup_errors") or []),
            "terms_held_by_family": dict(summary.get("terms_held_by_family") or {}),
            "note": (
                "Existing metadata transferred repeats a value the database already resolved; newly "
                "resolved is first-time evidence; confidence upgrades raise a stored level; "
                "corrections replace a placeholder. Supporting review cells are audit writes, never "
                "recovered metadata."
            ),
        },
        "authority_held": preview.get("authority_held") or [],
        "safety": {
            "read_only_plan": True,
            "one_operator_approval": True,
            "internal_batch_rows": SHEETS_BATCH_HARD_CAP,
            "drive_identity_reconciled": "exact file_id per row, re-read before writing",
            "before_after_every_cell": True,
            "live_drift_and_lock_checks": True,
            "formulas_and_protected_cells": "valueInputOption=RAW and per-field decision guards",
            "resume": "terminal rows skipped; in-progress batches reconciled from their own marker",
            "review_cells_are_not_recovered_metadata": True,
        },
        "move_authorized": False,
        "executable": False,
    }
    plan["plan_sha256"] = compute_master_sheet_sha256(plan)
    return plan


def summarize_master_sheet_plan(plan: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "plan_sha256": str(plan.get("plan_sha256") or ""),
        "preview_sha256": str(plan.get("preview_sha256") or ""),
        "spreadsheet_id": str(plan.get("spreadsheet_id") or ""),
        "field_selection": str(plan.get("field_selection") or ""),
        "writable_fields": list(plan.get("writable_fields") or []),
        "rows": int(plan.get("row_count") or 0),
        "cells": int(plan.get("cell_count") or 0),
        "metadata_fields": int(plan.get("metadata_field_writes") or 0),
        "type_only_repairs": int(plan.get("type_only_repair_writes") or 0),
        "review_cells": int(plan.get("review_cell_writes") or 0),
        "field_counts": dict(plan.get("field_counts") or {}),
        "outcomes": dict(plan.get("outcomes") or {}),
        "batches": (int(plan.get("row_count") or 0) + SHEETS_BATCH_HARD_CAP - 1)
        // SHEETS_BATCH_HARD_CAP,
    }


def _validate(plan: Mapping[str, Any], confirm_sha256: str, config: Config) -> List[Dict[str, Any]]:
    if not isinstance(plan, Mapping):
        raise RuntimeError("Refusing master Sheet write: plan must be a parsed JSON object.")
    if str(plan.get("kind") or "") != MASTER_SHEET_PLAN_KIND:
        raise RuntimeError("Refusing master Sheet write: plan kind is not a master Sheet plan.")
    version = int(plan.get("plan_version") or 0)
    if version < MASTER_SHEET_PLAN_VERSION:
        raise RuntimeError(
            f"Refusing master Sheet write: stale/superseded master plan (plan_version={version}). "
            f"Acoustic evidence is retired ({ACOUSTIC_RETIREMENT_VERSION}); generate a fresh preview "
            f"(plan_version>={MASTER_SHEET_PLAN_VERSION}) and approve its new digest."
        )
    if plan.get("acoustic_retired") is not True or str(plan.get("acoustic_retirement_version") or "") != ACOUSTIC_RETIREMENT_VERSION:
        raise RuntimeError(
            "Refusing master Sheet write: historical/superseded plan refused; acoustic evidence is "
            f"retired ({ACOUSTIC_RETIREMENT_VERSION}). Generate a fresh preview."
        )
    expected = str(plan.get("plan_sha256") or "")
    given = str(confirm_sha256 or "").strip()
    if not expected or given != expected or compute_master_sheet_sha256(plan) != expected:
        raise RuntimeError(
            "Refusing master Sheet write: --confirm-sha256 does not match the approved master digest."
        )
    if str(plan.get("spreadsheet_id") or "") != config.sheet_id:
        raise RuntimeError("Refusing master Sheet write: spreadsheet_id does not match SHEET_ID.")
    if not plan.get("schema_valid"):
        raise RuntimeError(
            f"Refusing master Sheet write: preview schema invalid ({plan.get('schema_error')})."
        )
    fields = [str(f) for f in plan.get("writable_fields") or []]
    if not fields or any(field not in FIELDS for field in fields):
        raise RuntimeError("Refusing master Sheet write: writable field selection is invalid.")
    rows = [dict(row) for row in plan.get("rows") or []]
    if not rows:
        raise RuntimeError("Refusing master Sheet write: the approved plan has no rows.")
    ids = [str(row.get("file_id") or "") for row in rows]
    if any(not fid for fid in ids) or len(set(ids)) != len(ids):
        raise RuntimeError("Refusing master Sheet write: blank or duplicate file IDs in the plan.")
    selected_scope = plan.get("selected_file_ids")
    if selected_scope is not None:
        scope_set = {str(x) for x in selected_scope if str(x).strip()}
        if any(fid not in scope_set for fid in ids):
            raise RuntimeError(
                "Refusing master Sheet write: plan contains row(s) outside its approved selected_file_ids scope."
            )
    for row in rows:
        fc_by_range = {
            str(change.get("range") or ""): change for change in (row.get("field_changes") or [])
        }
        for change in row.get("field_changes") or []:
            _chg_prov = [str(p) for p in (change.get("provenance") or []) if str(p).strip()]
            if any(is_acoustic_evidence_token(p) for p in _chg_prov) or classify_provenance(_chg_prov).get("hold"):
                raise RuntimeError(
                    "Refusing master Sheet write: plan contains an acoustic-retired or unknown-provenance "
                    f"field change at {change.get('range') or change.get('field') or '?'}; regenerate the preview."
                )
            fname = str(change.get("field") or "")
            if fname not in fields:
                raise RuntimeError(
                    "Refusing master Sheet write: a field outside the approved selection is present."
                )
            vtype = str(change.get("value_type") or "").strip().lower()
            if fname == "bpm":
                if vtype != "number":
                    raise RuntimeError(
                        f"Refusing master Sheet write: BPM change at {change.get('range')} lacks numeric value_type contract (got {vtype!r})."
                    )
                serialize_cell_value(change.get("after"), field="bpm", value_type="number")
            else:
                if vtype != "string":
                    raise RuntimeError(
                        f"Refusing master Sheet write: non-BPM field {fname!r} at {change.get('range')} must use string value_type (got {vtype!r})."
                    )
                if bool(change.get("type_only_repair", False)):
                    raise RuntimeError(
                        f"Refusing master Sheet write: type_only_repair is only valid for BPM (found on {fname!r})."
                    )
        for cell in row.get("cell_writes") or []:
            rng = str(cell.get("range") or "")
            vtype = str(cell.get("value_type") or "").strip().lower()
            if vtype not in ("number", "string"):
                raise RuntimeError(
                    f"Refusing master Sheet write: cell write at {rng} is missing explicit value_type contract (got {vtype!r})."
                )
            fc = fc_by_range.get(rng) or {}
            c_field = str(cell.get("field") or fc.get("field") or "").strip().lower()
            if c_field == "bpm":
                if vtype != "number":
                    raise RuntimeError(
                        f"Refusing master Sheet write: BPM cell write at {rng} must declare value_type='number' (got {vtype!r})."
                    )
                serialize_cell_value(cell.get("after"), field="bpm", value_type="number")
            else:
                if vtype != "string":
                    raise RuntimeError(
                        f"Refusing master Sheet write: non-BPM cell write at {rng} must declare value_type='string' (got {vtype!r})."
                    )
                if bool(cell.get("type_only_repair", False)):
                    raise RuntimeError(
                        f"Refusing master Sheet write: type_only_repair is forbidden on non-BPM cell {rng}."
                    )
    return rows


def _canonical_rows_for_ids(
    built: Mapping[str, Any], ids: Sequence[str]
) -> Dict[str, Dict[str, Any]]:
    wanted = set(ids)
    out: Dict[str, Dict[str, Any]] = {}
    for row in built.get("proposed_row_updates") or []:
        fid = str(row.get("file_id") or "")
        if fid in wanted:
            out[fid] = row
    return out


# Review columns that embed the preview generation time. They are audit cells written by the same
# engine run, not operator metadata; comparing them would make every rebuild look like drift. The
# executor's own pre-flight guard still protects them against a manual edit (it verifies their
# approved `before` value), so they are simply excluded from the *structural* comparison here.
_VOLATILE_REVIEW_COLUMNS = frozenset({"W", "Y"})


def _column_of(range_name: Any) -> str:
    text = str(range_name or "")
    cell = text.split("!", 1)[-1]
    column = ""
    for char in cell:
        if char.isalpha():
            column += char
        else:
            break
    return column.upper()


def _stable_cells(cells: Iterable[Mapping[str, Any]]) -> Dict[str, tuple]:
    out: Dict[str, tuple] = {}
    for cell in cells or []:
        range_name = str(cell.get("range") or "")
        if _column_of(range_name) in _VOLATILE_REVIEW_COLUMNS:
            continue
        out[range_name] = (
            str(cell.get("before") or ""),
            str(cell.get("after") or ""),
            str(cell.get("value_type") or ""),
            str(cell.get("before_value_type") or ""),
            bool(cell.get("type_only_repair", False)),
        )
    return out


def _row_matches_approved(approved: Mapping[str, Any], rebuilt: Mapping[str, Any]) -> bool:
    approved_fields = {
        (str(c.get("field") or ""), str(c.get("range") or "")): (
            str(c.get("before") or ""),
            str(c.get("after") or ""),
            str(c.get("value_type") or ""),
            str(c.get("before_value_type") or ""),
            bool(c.get("type_only_repair", False)),
        )
        for c in approved.get("field_changes") or []
    }
    rebuilt_fields = {
        (str(c.get("field") or ""), str(c.get("range") or "")): (
            str(c.get("before") or ""),
            str(c.get("after") or ""),
            str(c.get("value_type") or ""),
            str(c.get("before_value_type") or ""),
            bool(c.get("type_only_repair", False)),
        )
        for c in rebuilt.get("field_changes") or []
    }
    if approved_fields != rebuilt_fields:
        return False
    return _stable_cells(approved.get("cell_writes") or []) == _stable_cells(
        rebuilt.get("cell_writes") or []
    )


def execute_master_sheet_plan(
    config: Config,
    db: Database,
    sheets: Any,
    plan: Mapping[str, Any],
    confirm_sha256: str,
    *,
    sheet_index: Any,
    artist_rules: Optional[Iterable[Any]] = None,
    raw_rows_by_num: Optional[Dict[int, List[str]]] = None,
    raw_cell_types_by_range: Optional[Mapping[str, Mapping[str, Any]]] = None,
    protected_ranges: Optional[Sequence[Mapping[str, Any]]] = None,
    batch_size: int = SHEETS_BATCH_HARD_CAP,
    journal_path: Optional[Path] = None,
    use_database_lock: bool = True,
    progress_callback: Any = None,
) -> Dict[str, Any]:
    """Execute the approved master Sheet plan in automatic internal batches of at most 50 rows."""
    rows = _validate(plan, confirm_sha256, config)
    plan_sha = str(plan["plan_sha256"])
    manifest_id = master_manifest_id(MASTER_SHEETS_JOURNAL_KIND, plan_sha)
    previous = load_journal(db, manifest_id)
    refusal = refused_duplicate(previous, plan_sha256=plan_sha)
    if refusal:
        raise RuntimeError(refusal)
    kwargs = dict(
        rows=rows,
        plan_sha=plan_sha,
        manifest_id=manifest_id,
        previous=previous,
        sheet_index=sheet_index,
        artist_rules=artist_rules,
        raw_rows_by_num=raw_rows_by_num,
        raw_cell_types_by_range=raw_cell_types_by_range,
        protected_ranges=protected_ranges,
        batch_size=batch_size,
        journal_path=journal_path,
        progress_callback=progress_callback,
    )
    if use_database_lock:
        with master_execution_lock(config, journal=previous, db=db):
            return _execute_locked(config, db, sheets, plan, **kwargs)
    return _execute_locked(config, db, sheets, plan, **kwargs)


def _execute_locked(
    config: Config,
    db: Database,
    sheets: Any,
    plan: Mapping[str, Any],
    *,
    rows: List[Dict[str, Any]],
    plan_sha: str,
    manifest_id: str,
    previous: Mapping[str, Any],
    sheet_index: Any,
    artist_rules: Optional[Iterable[Any]],
    raw_rows_by_num: Optional[Dict[int, List[str]]],
    raw_cell_types_by_range: Optional[Mapping[str, Mapping[str, Any]]],
    protected_ranges: Optional[Sequence[Mapping[str, Any]]],
    batch_size: int,
    journal_path: Optional[Path],
    progress_callback: Any,
) -> Dict[str, Any]:
    journal: Dict[str, Any] = {
        "manifest_id": manifest_id,
        "kind": MASTER_SHEETS_JOURNAL_KIND,
        "execution_mode": "master",
        "plan_sha256": plan_sha,
        "preview_sha256": str(plan.get("preview_sha256") or ""),
        "spreadsheet_id": str(plan.get("spreadsheet_id") or ""),
        "writable_fields": list(plan.get("writable_fields") or []),
        "created_utc": str(previous.get("created_utc") or _utc_iso()),
        "status": "in_progress",
        "items": dict(previous.get("items") or {}),
        "batches": list(previous.get("batches") or []),
        "resumed": bool(previous),
    }
    progress = MasterProgress(
        total=len(rows),
        operation="master Sheet write",
        batch_size=max(1, min(int(batch_size), SHEETS_BATCH_HARD_CAP)),
        started_utc=str((previous.get("progress") or {}).get("started_utc") or ""),
    )
    prior = summarize_items(previous) if previous else {}
    progress.moved = int(prior.get("written", 0) or 0) + int(prior.get("already_applied", 0) or 0)
    progress.failed = int(prior.get("failed", 0) or 0)
    progress.held = int(prior.get("held_recheck", 0) or 0) + int(prior.get("drift_held", 0) or 0)
    progress.completed = min(len(rows), progress.moved + progress.failed + progress.held)
    progress.resume_available = bool(previous)
    journal["progress"] = progress.snapshot()
    save_journal(db, manifest_id, journal, journal_path)

    selection = select_resumable(journal, rows)
    pending = list(selection["pending"])
    # A sheet batch left in_progress is safely reconcilable: the executor's marker lifecycle reads
    # the live cells and writes only what is still missing, so it is included (not blindly retried).
    retryable = {
        str(entry.get("file_id") or "")
        for entry in selection["needs_reconcile"]
        if str(entry.get("state") or "") == "in_progress"
    }
    pending += [
        row
        for row in rows
        if str(row.get("file_id") or "") in retryable
        and str(row.get("file_id") or "") not in {str(p.get("file_id") or "") for p in pending}
    ]
    pending.sort(key=lambda row: int(row.get("row_num") or 0))

    batch_index = len(journal.get("batches") or [])
    for chunk in chunked(pending, max(1, min(int(batch_size), SHEETS_BATCH_HARD_CAP))):
        batch_index += 1
        labels = [str(row.get("file_id") or "") for row in chunk]
        progress.begin_batch(batch_index)
        progress.begin_item(str(chunk[0].get("track_name") or chunk[0].get("file_id") or ""))
        if progress_callback:
            progress_callback(progress.snapshot())
        approved_by_id = {str(row["file_id"]): row for row in chunk}
        batch_raw_types: Optional[Dict[str, Dict[str, Any]]] = (
            dict(raw_cell_types_by_range) if raw_cell_types_by_range is not None else None
        )
        if batch_raw_types is None and callable(getattr(sheets, "read_cells_user_entered", None)):
            chunk_ranges = sorted(
                {
                    str(cw.get("range") or "")
                    for row in chunk
                    for cw in (row.get("cell_writes") or [])
                    if str(cw.get("range") or "")
                    and (
                        str(cw.get("field") or "") in FIELDS
                        or str(cw.get("value_type") or "") == "number"
                        or bool(cw.get("type_only_repair"))
                    )
                }
            )
            if chunk_ranges:
                try:
                    batch_raw_types = sheets.read_cells_user_entered(config.sheet_id, chunk_ranges)
                except Exception:  # noqa: BLE001 - preflight in executor still fails closed
                    batch_raw_types = None
        rebuilt = build_tracks_write_preview(
            db=db,
            config=config,
            sheet_index=sheet_index,
            artist_rules=artist_rules,
            raw_rows_by_num=raw_rows_by_num,
            max_row_updates=len(chunk),
            file_ids=labels,
            writable_fields=list(plan.get("writable_fields") or []),
            catalogue_only=bool(plan.get("catalogue_only")),
            raw_cell_types_by_range=batch_raw_types,
            protected_ranges=protected_ranges,
        )
        rebuilt_by_id = _canonical_rows_for_ids(rebuilt, labels)
        accepted: List[str] = []
        for fid in labels:
            approved_row = approved_by_id[fid]
            candidate = rebuilt_by_id.get(fid)
            if candidate is None or not _row_matches_approved(approved_row, candidate):
                merge_item_states(
                    journal,
                    [
                        {
                            "file_id": fid,
                            "name": str(approved_row.get("track_name") or ""),
                            "state": "drift_held",
                            "detail": (
                                "rebuilt preview differs from the approved before/after values or "
                                "fields; this row is held for a fresh preview"
                            ),
                        }
                    ],
                )
                progress.record("held")
                continue
            accepted.append(fid)

        if not accepted:
            journal.setdefault("batches", []).append(
                {
                    "index": batch_index,
                    "status": "drift_held",
                    "file_ids": labels,
                    "counts": {"rows": 0, "cells": 0},
                }
            )
            journal["progress"] = progress.snapshot()
            save_journal(db, manifest_id, journal, journal_path)
            continue

        if len(accepted) != len(labels):
            # Never widen or shrink a batch implicitly: rebuild the executable preview for exactly
            # the rows that still match the approval, under its own digest.
            rebuilt = build_tracks_write_preview(
                db=db,
                config=config,
                sheet_index=sheet_index,
                artist_rules=artist_rules,
                raw_rows_by_num=raw_rows_by_num,
                max_row_updates=len(accepted),
                file_ids=accepted,
                writable_fields=list(plan.get("writable_fields") or []),
                catalogue_only=bool(plan.get("catalogue_only")),
                raw_cell_types_by_range=batch_raw_types,
                protected_ranges=protected_ranges,
            )
        payload = dict(rebuilt)
        prior_batch = next(
            (
                batch
                for batch in journal.get("batches") or []
                if batch.get("approval_id") and sorted(batch.get("file_ids") or []) == sorted(accepted)
            ),
            None,
        )
        if prior_batch:
            payload["approval_id"] = str(prior_batch["approval_id"])
        has_numeric_or_repair = any(
            str(cw.get("value_type") or "") == "number" or bool(cw.get("type_only_repair"))
            for row_u in (payload.get("proposed_row_updates") or [])
            for cw in (row_u.get("cell_writes") or [])
        )
        try:
            result = execute_approved_tracks_writes(
                config,
                db,
                sheets,
                payload,
                str(payload.get("preview_sha256") or ""),
                max_row_updates=max(1, min(len(accepted), SHEETS_BATCH_HARD_CAP)),
            )
            status = str(result.get("status") or "")
            verification = dict(result.get("verification") or {})
            if status == "applied_verification_mismatch" or verification.get("status") == "mismatch":
                ok = False
            elif has_numeric_or_repair and (
                verification.get("status") != "verified" or not verification.get("type_verified")
            ):
                ok = False
            else:
                ok = status in (
                    "applied",
                    "applied_verified",
                    "applied_verified_recovered",
                    "applied_verified_recovered_partial",
                    "already_applied",
                    "already_applied_verified",
                    "noop_empty_preview",
                )
            state = "written" if ok else "failed"
            detail = status
        except Exception as exc:
            result = {}
            state = "held_recheck"
            detail = f"write refused or drift detected before mutation: {config.redact(exc)}"
        batch_record = {
            "index": batch_index,
            "status": str(result.get("status") or state),
            "approval_id": str(payload.get("approval_id") or ""),
            "preview_sha256": str(payload.get("preview_sha256") or ""),
            "manifest_id": str(result.get("manifest_id") or ""),
            "file_ids": accepted,
            "counts": {
                "rows": int(result.get("rows_updated", 0) or 0),
                "cells": int(result.get("cells_updated", 0) or 0),
            },
            "verification": result.get("verification") or {},
            "detail": detail,
        }
        journal.setdefault("batches", []).append(batch_record)
        merge_item_states(
            journal,
            [
                {
                    "file_id": fid,
                    "name": str(approved_by_id[fid].get("track_name") or ""),
                    "state": state,
                    "detail": detail,
                }
                for fid in accepted
            ],
        )
        for _ in accepted:
            progress.record("moved" if state == "written" else ("failed" if state == "failed" else "held"))
        journal["progress"] = progress.snapshot()
        save_journal(db, manifest_id, journal, journal_path)
        if progress_callback:
            progress_callback(progress.snapshot())

    if progress.completed < len(rows):
        for _ in range(len(rows) - progress.completed):
            progress.record("skipped")

    states = summarize_items(journal)
    written_ids = {
        fid
        for fid, record in item_records(journal).items()
        if str(record.get("state") or "") in ("written", "already_applied")
    }
    recovered_by_field: Dict[str, int] = {field: 0 for field in FIELDS}
    type_only_repairs_written = 0
    cells_written = 0
    for row in rows:
        if str(row.get("file_id") or "") not in written_ids:
            continue
        for change in row.get("field_changes") or []:
            if change.get("type_only_repair"):
                type_only_repairs_written += 1
            else:
                field = str(change.get("field") or "")
                recovered_by_field[field] = recovered_by_field.get(field, 0) + 1
        cells_written += len(row.get("cell_writes") or [])
    failed = int(states.get("failed", 0) or 0)
    held = int(states.get("held_recheck", 0) or 0) + int(states.get("drift_held", 0) or 0)
    pending_left = int(states.get("planned", 0) or 0) + int(states.get("pending", 0) or 0)
    executed = len(written_ids)
    unresolved = failed + held + pending_left
    if previous and executed and not unresolved:
        status = "resumed"
    else:
        status = "partial" if executed and unresolved else (
            "applied" if executed else ("failed" if unresolved else "noop")
        )
    progress.finish(status)
    progress.resume_available = bool(unresolved)
    journal["status"] = status
    journal["state_counts"] = states
    journal["counts"] = {
        "rows_approved": len(rows),
        "rows_written": executed,
        "metadata_fields_written": sum(recovered_by_field.values()),
        "type_only_repairs_written": type_only_repairs_written,
        "supporting_cells_written": cells_written,
        "failed": failed,
        "held": held,
        "pending": pending_left,
    }
    journal["recovered_by_field"] = recovered_by_field
    journal["progress"] = progress.snapshot()
    save_journal(db, manifest_id, journal, journal_path)
    return {
        "manifest_id": manifest_id,
        "plan_sha256": plan_sha,
        "status": status,
        "counts": journal["counts"],
        "state_counts": states,
        "recovered_by_field": recovered_by_field,
        "batches": len(journal.get("batches") or []),
        "rollback_manifests": [
            str(batch.get("manifest_id") or "")
            for batch in journal.get("batches") or []
            if batch.get("manifest_id")
        ],
        "progress": journal["progress"],
        "items": [item_records(journal).get(str(row.get("file_id") or ""), {}) for row in rows],
    }


def build_master_sheet_rollback(db: Database, manifest_id: str) -> Dict[str, Any]:
    """Plan the rollback of every per-batch write manifest recorded by a master journal."""
    journal = load_journal(db, manifest_id)
    if not journal or journal.get("kind") != MASTER_SHEETS_JOURNAL_KIND:
        raise RuntimeError(f"No master Sheet journal named '{manifest_id}'.")
    tasks: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    for batch in journal.get("batches") or []:
        batch_manifest = str(batch.get("manifest_id") or "")
        if not batch_manifest:
            continue
        manifest = db.get_rollback_manifest(batch_manifest) or {}
        if not manifest or manifest.get("kind") != "tracks_approved_write":
            skipped.append({"manifest_id": batch_manifest, "reason": "no tracks_approved_write manifest"})
            continue
        tasks.append(
            {
                "manifest_id": batch_manifest,
                "rows": [str(row.get("file_id") or "") for row in manifest.get("row_updates") or []],
                "cells": sum(
                    len(row.get("cell_writes") or []) for row in manifest.get("row_updates") or []
                ),
                "preview_sha256": str(manifest.get("preview_sha256") or ""),
            }
        )
    plan: Dict[str, Any] = {
        "plan_version": MASTER_SHEET_PLAN_VERSION,
        "mode": MASTER_SHEETS_ROLLBACK_KIND,
        "created_utc": _utc_iso(),
        "source_journal": str(manifest_id),
        "write_plan_sha256": str(journal.get("plan_sha256") or ""),
        "tasks": tasks,
        "skipped": skipped,
    }
    plan["plan_sha256"] = canonical_digest(
        MASTER_SHEETS_ROLLBACK_KIND,
        {"source_journal": plan["source_journal"], "tasks": tasks},
    )
    return plan


def execute_master_sheet_rollback(
    config: Config,
    db: Database,
    sheets: Any,
    plan: Mapping[str, Any],
    confirm_sha256: str,
    *,
    accept_manual_edit_overwrite: bool = False,
) -> Dict[str, Any]:
    if str(plan.get("mode") or "") != MASTER_SHEETS_ROLLBACK_KIND:
        raise RuntimeError("Refusing master Sheet rollback: wrong plan mode.")
    expected = str(plan.get("plan_sha256") or "")
    given = str(confirm_sha256 or "").strip()
    recomputed = canonical_digest(
        MASTER_SHEETS_ROLLBACK_KIND,
        {"source_journal": str(plan.get("source_journal") or ""), "tasks": plan.get("tasks") or []},
    )
    if not expected or given != expected or recomputed != expected:
        raise RuntimeError("Refusing master Sheet rollback: --confirm-sha256 does not match the plan.")
    results: List[Dict[str, Any]] = []
    for task in plan.get("tasks") or []:
        try:
            result = rollback_sheets_manifest(
                config,
                db,
                sheets,
                str(task.get("manifest_id") or ""),
                allow_manual_edit_overwrite=bool(accept_manual_edit_overwrite),
            )
        except Exception as exc:
            result = {"status": "failed", "detail": config.redact(exc)}
        results.append({"manifest_id": task.get("manifest_id"), "result": result})
    restored = sum(int(r["result"].get("cells_restored", 0) or 0) for r in results)
    failed = sum(1 for r in results if str(r["result"].get("status") or "") in ("failed", "unverified"))
    return {
        "status": "partial" if restored and failed else ("applied" if restored else "noop"),
        "cells_restored": restored,
        "batches": len(results),
        "failed": failed,
        "results": results,
    }
