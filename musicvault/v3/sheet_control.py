"""Guarded exact-ID Sheet preview/sync and dropdown preview for MusicVault V3.0.3.3.

Only rows explicitly approved by exact Drive file ID are considered.  The wrapper
previews against the live V3 Sheet, hashes the exact plan, re-reads immediately
before applying, writes only through the existing outbox/CAS/journal path and
never flushes out-of-scope rows.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Mapping, Optional, Sequence

from . import LEGACY_SHEET_ID
from .schema import V3Database
from .sheet_v2 import (
    COLUMNS,
    COL_LETTER,
    HEADERS,
    HEADERS_KEYS_FOR_SYNC,
    HEADER_TO_KEY,
    KEY_TO_COL,
    TAB_SYSTEM_LISTS,
    TAB_TRACKS,
    SheetV2Hold,
    _header_layout,
    _parse_value,
    _unformula_value,
    _val_str,
    build_projection_rows,
    classify_engine_cell_change,
    enqueue_projection_diff,
    flush_outbox,
    formula_safe_text,
    validate_target_sheet_id,
)
from .taxonomy import OWNER_TAXONOMY, subgenre_options_for_parent
from .util import canonical_json, utc_iso

SHEET_EXACT_PLAN_VERSION = "v303_sheet_exact_plan_1"
SHEET_SYNC_CONFIRM_PHRASE = "SYNC EXACT SHEET ROWS"
MAX_SHEET_ROWS_PER_RUN = 5
TITLE_PROTECTED_KEYS = ("artist", "title")


class SheetControlError(RuntimeError):
    pass


class SheetControlHold(SheetControlError):
    pass


def _digest(obj: Any) -> str:
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def _normalise_exact_ids(exact_file_ids: Sequence[str], *, max_rows: int = MAX_SHEET_ROWS_PER_RUN) -> List[str]:
    if exact_file_ids is None:
        raise SheetControlHold("exact_file_ids_required")
    ids = [str(x).strip() for x in exact_file_ids if str(x).strip()]
    if not ids:
        raise SheetControlHold("exact_file_ids_required")
    if len(ids) != len(set(ids)):
        raise SheetControlHold("exact_file_ids_duplicate")
    if len(ids) > MAX_SHEET_ROWS_PER_RUN:
        raise SheetControlHold(f"exact_file_ids_exceed_sheet_cap:max_{MAX_SHEET_ROWS_PER_RUN}")
    if len(ids) > max(1, int(max_rows or MAX_SHEET_ROWS_PER_RUN)):
        raise SheetControlHold(f"exact_file_ids_exceed_max_rows:{max_rows}")
    return ids


def _snapshot_digest(values: Sequence[Sequence[Any]]) -> str:
    return _digest([[("" if c is None else c) for c in row] for row in values])


def preview_sheet_exact(
    db: V3Database,
    transport: Any,
    spreadsheet_id: str,
    exact_file_ids: Sequence[str],
    *,
    legacy_sheet_id: str = LEGACY_SHEET_ID,
    max_rows: int = MAX_SHEET_ROWS_PER_RUN,
) -> Dict[str, Any]:
    """Read-only exact-ID Sheet plan using raw/effective values and latest state."""
    sid = str(spreadsheet_id or "").strip()
    validate_target_sheet_id(sid, legacy_sheet_id=legacy_sheet_id)
    ids = _normalise_exact_ids(exact_file_ids, max_rows=max_rows)
    allowed = set(ids)
    rows = build_projection_rows(db)
    by_id = {r.file_id: r for r in rows}
    missing_db = sorted(allowed - set(by_id))
    if missing_db:
        raise SheetControlHold("sheet_exact_ids_missing_in_db:" + ",".join(missing_db))
    track_range = f"'{TAB_TRACKS}'!A:Z"
    got = transport.get_values(sid, [track_range])
    if not isinstance(got, dict) or track_range not in got or not isinstance(got.get(track_range), list):
        raise SheetControlHold("sheet_read_incomplete")
    values = got[track_range]
    if any(not isinstance(r, (list, tuple)) for r in values):
        raise SheetControlHold("sheet_read_incomplete")
    layout = _header_layout(
        values, headers=HEADERS, header_to_key=HEADER_TO_KEY, tab=TAB_TRACKS,
        duplicate_prefix="duplicate_drive_id_in_sheet",
    )
    sheet_by_id = layout["by_id"]
    col_map = layout["col_map"]
    missing_sheet = sorted(allowed - set(sheet_by_id))
    if missing_sheet:
        raise SheetControlHold("sheet_exact_ids_missing_in_sheet:" + ",".join(missing_sheet))
    missing_new = [by_id[fid] for fid in ids if fid not in sheet_by_id]
    if missing_new:
        raise SheetControlHold("sheet_exact_append_refused:" + ",".join(fid for fid in ids if fid not in sheet_by_id))

    exact_rows_snapshot = []
    for fid in ids:
        ridx, srow = sheet_by_id[fid]
        exact_rows_snapshot.append({"file_id": fid, "row": ridx, "values": list(srow)})
    snapshot_sha = _snapshot_digest([r["values"] for r in exact_rows_snapshot])

    with db.reader() as conn:
        observed_all = {
            (str(r["file_id"]), str(r["column_name"])): str(r["last_observed_value"])
            for r in conn.execute(
                "SELECT file_id, column_name, last_observed_value FROM sync_state "
                "WHERE spreadsheet_id=? AND tab_name=?",
                (sid, TAB_TRACKS),
            ).fetchall()
        }
        pending_all = [
            dict(r) for r in conn.execute(
                "SELECT outbox_id, file_id, field_name, value_json, expected_before_json, status, attempts "
                "FROM sync_outbox WHERE target_spreadsheet_id=? AND status IN ('pending','in_flight') "
                "ORDER BY outbox_id",
                (sid,),
            ).fetchall()
        ]

    cells: List[Dict[str, Any]] = []
    noops: List[Dict[str, Any]] = []
    preserved: List[Dict[str, Any]] = []
    format_ignored: List[Dict[str, Any]] = []
    for fid in ids:
        row = by_id[fid]
        ridx, srow = sheet_by_id[fid]
        rev_cell = srow[col_map["revision"]] if len(srow) > col_map["revision"] else ""
        try:
            sheet_obs_rev = int(float(rev_cell)) if str(rev_cell or "").strip() else 0
        except Exception:
            sheet_obs_rev = 0
        observed = {k[1]: v for k, v in observed_all.items() if k[0] == fid}
        for key in HEADERS_KEYS_FOR_SYNC:
            if key == "file_id":
                continue
            desired: Any = row.values.get(key, "")
            if key == "revision":
                desired = max(int(row.revision), sheet_obs_rev)
            current_raw = srow[col_map[key]] if len(srow) > col_map[key] else ""
            current_val, _typ = _parse_value(key, current_raw)
            editable_col = bool(COLUMNS[KEY_TO_COL[key]]["editable"])
            if not editable_col and key != "revision":
                if _val_str(_unformula_value(current_raw)) == _val_str(_unformula_value(desired)):
                    if _val_str(current_raw) != _val_str(desired):
                        format_ignored.append({"file_id": fid, "key": key, "current_raw": current_raw,
                                               "projected": desired})
                    continue
                cls = classify_engine_cell_change(row, key, current_raw, desired)
                if cls == "no_difference":
                    format_ignored.append({"file_id": fid, "key": key, "current_raw": current_raw,
                                           "projected": desired, "classification": cls})
                    continue
                if cls in ("placeholder_version_preserved", "meaningful_sheet_version_preserved"):
                    noops.append({"file_id": fid, "key": key, "current_raw": current_raw,
                                  "projected": desired, "classification": cls})
                    continue
            # Preserve non-empty user values when resolver is missing/held/candidate.
            if key in ("genre", "subgenre", "bpm", "key") and not desired and current_val not in ("", None):
                if row.field_states.get(key) not in ("accepted", "verified", "manual"):
                    preserved.append({"file_id": fid, "key": key, "reason": "resolver_not_ready_preserves_user_value",
                                      "current": current_val, "state": row.field_states.get(key)})
                    continue
            if key in ("genre", "subgenre", "bpm", "key") and not desired:
                noops.append({"file_id": fid, "key": key, "reason": "empty_not_projected"})
                continue
            desired_norm = int(desired) if key == "bpm" and desired not in ("", None) else desired
            if str(current_val if current_val is not None else "") == str(desired_norm if desired_norm is not None else ""):
                continue
            if key in ("genre", "subgenre", "bpm", "key", "genre_lock", "subgenre_lock", "bpm_lock", "key_lock", "notes", "energy", "filth"):
                prev_obs = str(observed.get(key, ""))
                if str(current_raw if current_raw is not None else "") != prev_obs:
                    preserved.append({"file_id": fid, "key": key, "reason": "newer_unapplied_user_edit_preserved",
                                      "current": current_raw, "observed": prev_obs, "projected": desired_norm})
                    continue
            if observed.get(key) == str(desired_norm) and str(current_raw) == str(desired_norm):
                continue
            cell_value = formula_safe_text(desired_norm) if key not in ("bpm", "revision") else int(desired_norm)
            cells.append({
                "file_id": fid,
                "row": ridx,
                "key": key,
                "column": COL_LETTER[key],
                "cell_range": f"'{TAB_TRACKS}'!{COL_LETTER[key]}{ridx}",
                "expected_before": current_raw,
                "expected_before_effective": _unformula_value(current_raw),
                "projected": desired,
                "desired": desired_norm,
                "cell_value": cell_value,
                "value_type": "number" if key in ("bpm", "revision") else "string",
                "sheet_revision": sheet_obs_rev,
                "db_projection_revision": int(row.revision),
                "editable": editable_col,
            })

    cells.sort(key=lambda c: (c["file_id"], c["key"]))
    blocked: List[str] = []
    exact_pending = [p for p in pending_all if str(p["file_id"]) in allowed]
    outside_pending = [p for p in pending_all if str(p["file_id"]) not in allowed]
    if exact_pending:
        blocked.append("preexisting_pending_or_inflight_outbox_for_exact_ids_requires_review:" +
                       ",".join(str(p["outbox_id"]) for p in exact_pending[:10]))
    if outside_pending:
        blocked.append("out_of_scope_pending_outbox_would_be_blocked_by_existing_guard:" +
                       ",".join(sorted({str(p["file_id"]) for p in outside_pending})[:10]))
    for p in exact_pending:
        if str(p.get("status")) == "in_flight":
            blocked.append("ambiguous_inflight_outbox_requires_manual_readback_before_retry")
    rows_with_changes = sorted({c["file_id"] for c in cells})
    if len(rows_with_changes) > max(1, int(max_rows or MAX_SHEET_ROWS_PER_RUN)):
        blocked.append(f"rows_with_changes_exceed_max:{max_rows}")
    for c in cells:
        # A filename/path reconciliation never needs title/artist edits; block unexpected
        # title/artist projection changes so they cannot be written by this scoped path.
        if c["key"] in TITLE_PROTECTED_KEYS:
            blocked.append(f"protected_track_text_change_requires_separate_review:{c['file_id']}:{c['key']}")

    digest_input = {
        "schema": SHEET_EXACT_PLAN_VERSION,
        "spreadsheet_id": sid,
        "exact_file_ids": sorted(ids),
        "exact_sheet_snapshot_sha256": snapshot_sha,
        "cells": cells,
        "max_rows": int(max_rows or MAX_SHEET_ROWS_PER_RUN),
    }
    plan_digest = _digest(digest_input)
    return {
        "schema": SHEET_EXACT_PLAN_VERSION,
        "generated_utc": utc_iso(),
        "mode": "read_only_preview_no_mutation",
        "auto_action": "none_no_sheet_write",
        "spreadsheet_id": sid,
        "exact_file_ids": sorted(ids),
        "max_rows": int(max_rows or MAX_SHEET_ROWS_PER_RUN),
        "rows_with_changes": rows_with_changes,
        "rows_with_changes_count": len(rows_with_changes),
        "cells": cells,
        "cell_count": len(cells),
        "noops": noops,
        "preserved_values": preserved,
        "format_ignored": format_ignored,
        "exact_pending_outbox": exact_pending,
        "outside_pending_outbox_count": len(outside_pending),
        "blocked_reasons": sorted(set(blocked)),
        "blocked": bool(blocked),
        "exact_sheet_snapshot_sha256": snapshot_sha,
        "plan_digest": plan_digest,
        "_sheet_values": values,
        "_sheet_rows_by_id": sheet_by_id,
        "_col_map": col_map,
    }


def _public_preview(preview: Mapping[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in preview.items() if not str(k).startswith("_")}


def sync_sheet_exact(
    db: V3Database,
    transport: Any,
    spreadsheet_id: str,
    plan_digest: str,
    exact_file_ids: Sequence[str],
    *,
    confirm: bool = False,
    legacy_sheet_id: str = LEGACY_SHEET_ID,
    max_rows: int = MAX_SHEET_ROWS_PER_RUN,
    actor: str = "owner",
) -> Dict[str, Any]:
    """Apply one digest-bound exact-row Sheet projection sync with no automatic retry."""
    if not confirm:
        raise SheetControlHold("sheet_sync_requires_explicit_confirmation")
    if not str(plan_digest or "").strip():
        raise SheetControlHold("sheet_sync_requires_plan_digest")
    sid = str(spreadsheet_id or "").strip()
    validate_target_sheet_id(sid, legacy_sheet_id=legacy_sheet_id)
    ids = _normalise_exact_ids(exact_file_ids, max_rows=max_rows)
    preview = preview_sheet_exact(
        db, transport, sid, ids, legacy_sheet_id=legacy_sheet_id, max_rows=max_rows,
    )
    if preview["plan_digest"] != plan_digest:
        raise SheetControlHold("sheet_plan_digest_mismatch_reread_required")
    if preview["blocked"]:
        raise SheetControlHold("sheet_plan_blocked:" + ";".join(preview["blocked_reasons"]))
    if not preview["cells"]:
        return {
            "status": "no_op",
            "ok": True,
            "spreadsheet_id": sid,
            "exact_file_ids": sorted(ids),
            "plan_digest": plan_digest,
            "rows_changed": [],
            "rows_changed_count": 0,
            "applied_cells": [],
            "applied_cells_count": 0,
            "preview": _public_preview(preview),
            "auto_action": "none_no_sheet_write",
        }

    # Capture non-target/Tracks snapshot before writes for post-write readback.
    values_before = [list(r) for r in preview["_sheet_values"]]
    before_layout = _header_layout(
        values_before, headers=HEADERS, header_to_key=HEADER_TO_KEY, tab=TAB_TRACKS,
        duplicate_prefix="duplicate_drive_id_in_sheet",
    )
    before_rows = {
        fid: (ridx, list(srow)) for fid, (ridx, srow) in before_layout["by_id"].items()
    }
    expected_cells = {
        (c["file_id"], c["key"]): c for c in preview["cells"]
    }

    with db.reader() as conn:
        max_outbox_before = int(conn.execute("SELECT COALESCE(MAX(outbox_id),0) FROM sync_outbox").fetchone()[0])

    enqueue_res = enqueue_projection_diff(
        db, transport, sid, sheet_values=values_before, exact_file_ids=ids,
    )
    if int(enqueue_res.get("appended_rows") or 0) != 0:
        raise SheetControlHold("sheet_unexpected_append_detected")
    with db.reader() as conn:
        new_outbox = [
            dict(r) for r in conn.execute(
                "SELECT outbox_id, file_id, field_name, value_json, expected_before_json, status, attempts "
                "FROM sync_outbox WHERE target_spreadsheet_id=? AND outbox_id>? ORDER BY outbox_id",
                (sid, max_outbox_before),
            ).fetchall()
        ]
        pending_after_enqueue = [
            dict(r) for r in conn.execute(
                "SELECT outbox_id, file_id, field_name, status FROM sync_outbox "
                "WHERE target_spreadsheet_id=? AND status IN ('pending','in_flight')",
                (sid,),
            ).fetchall()
        ]
    got_keys = {(str(r["file_id"]), str(r["field_name"])) for r in new_outbox}
    if got_keys != set(expected_cells.keys()) or len(new_outbox) != len(expected_cells):
        raise SheetControlHold("sheet_enqueued_cells_do_not_match_reviewed_plan")
    outside_pending_after = sorted({
        str(r["file_id"]) for r in pending_after_enqueue if str(r["file_id"]) not in set(ids)
    })
    if outside_pending_after:
        raise SheetControlHold("sheet_outbox_outside_scope_present:" + ",".join(outside_pending_after[:10]))
    for r in new_outbox:
        key = (str(r["file_id"]), str(r["field_name"]))
        if key not in expected_cells:
            raise SheetControlHold("sheet_enqueued_cell_key_mismatch")

    # max_attempts=1: one attempt only; ambiguous ACK leaves an in_flight/failed
    # row for manual readback instead of an automatic retry.
    flush_res = flush_outbox(
        db, transport, sid, batch_size=min(5, max(1, len(new_outbox))),
        max_attempts=1, exact_file_ids=ids,
    )
    after_got = transport.get_values(sid, [f"'{TAB_TRACKS}'!A:Z"])
    values_after = after_got.get(f"'{TAB_TRACKS}'!A:Z", [])
    after_layout = _header_layout(
        values_after, headers=HEADERS, header_to_key=HEADER_TO_KEY, tab=TAB_TRACKS,
        duplicate_prefix="duplicate_drive_id_in_sheet", allow_duplicates=True,
    )
    after_by_id = after_layout["by_id"]
    col_map = after_layout["col_map"]
    readback_errors: List[str] = []
    applied_cells: List[Dict[str, Any]] = []
    for (fid, key), c in sorted(expected_cells.items()):
        if fid not in after_by_id:
            readback_errors.append(f"row_missing_after:{fid}")
            continue
        ridx, srow = after_by_id[fid]
        cell_raw = srow[col_map[key]] if len(srow) > col_map[key] else ""
        if str(cell_raw) != str(c["cell_value"]):
            readback_errors.append(f"cell_mismatch_after:{fid}:{key}:{cell_raw!r}!={c['cell_value']!r}")
        applied_cells.append({
            "file_id": fid, "key": key, "cell_range": f"'{TAB_TRACKS}'!{COL_LETTER[key]}{ridx}",
            "before": c["expected_before"], "after": cell_raw, "desired": c["cell_value"],
        })
    # Verify every non-target row/cell and non-target target-row cell stayed unchanged.
    if len(values_before) != len(values_after):
        readback_errors.append(f"grid_row_count_changed:{len(values_before)}->{len(values_after)}")
    else:
        for fid, (ridx, old_row) in before_rows.items():
            if ridx > len(values_after):
                readback_errors.append(f"row_missing_for_snapshot:{fid}")
                continue
            new_row = list(values_after[ridx - 1]) if len(values_after) >= ridx else []
            for idx in range(max(len(old_row), len(new_row))):
                old_v = old_row[idx] if idx < len(old_row) else ""
                new_v = new_row[idx] if idx < len(new_row) else ""
                key = next((c["key"] for c in COLUMNS if KEY_TO_COL[c["key"]] == idx), "")
                if fid in ids and (fid, key) in expected_cells:
                    continue
                if str(old_v) != str(new_v):
                    readback_errors.append(f"unexpected_non_target_change:{fid}:{key}:{old_v!r}->{new_v!r}")

    with db.reader() as conn:
        outbox_after = [
            dict(r) for r in conn.execute(
                "SELECT outbox_id, file_id, field_name, status, attempts FROM sync_outbox "
                "WHERE target_spreadsheet_id=? AND outbox_id>? ORDER BY outbox_id",
                (sid, max_outbox_before),
            ).fetchall()
        ]
        journal_rows = [
            dict(r) for r in conn.execute(
                "SELECT journal_id, row_file_id, column_name, old_value_json, new_value_json, result, detail_json, created_utc "
                "FROM sheet_edit_journal WHERE spreadsheet_id=? AND result='applied' AND row_file_id IN (%s) "
                "ORDER BY journal_id DESC LIMIT ?" % ",".join("?" for _ in ids),
                (sid, *ids, max(1, len(preview["cells"]) * 2)),
            ).fetchall()
        ]
    not_applied = [r for r in outbox_after if str(r["status"]) != "applied"]
    ok = (
        not readback_errors
        and int(flush_res.get("failed") or 0) == 0
        and int(flush_res.get("conflicts") or 0) == 0
        and not not_applied
        and int(flush_res.get("applied") or 0) == len(expected_cells)
    )
    changed_ids = sorted({str(r["file_id"]) for r in outbox_after if str(r["status"]) == "applied"})
    return {
        "status": "verified" if ok else "hold_or_partial",
        "ok": ok,
        "spreadsheet_id": sid,
        "exact_file_ids": sorted(ids),
        "plan_digest": plan_digest,
        "rows_changed": changed_ids,
        "rows_changed_count": len(changed_ids),
        "applied_cells": applied_cells,
        "applied_cells_count": sum(1 for r in outbox_after if str(r["status"]) == "applied"),
        "enqueue_result": enqueue_res,
        "flush_result": flush_res,
        "outbox_after": outbox_after,
        "readback_errors": readback_errors,
        "journal_rows": journal_rows,
        "preview": _public_preview(preview),
        "auto_action": "none_no_drive_or_metadata_write",
        "note": "No automatic retry after an ambiguous ACK; failed/in-flight rows require readback and review.",
    }


def preview_subgenre_dropdowns(
    transport: Any,
    spreadsheet_id: str,
    *,
    legacy_sheet_id: str = LEGACY_SHEET_ID,
) -> Dict[str, Any]:
    """Preview owner-taxonomy subgenre dropdown options and current Sheet lists; read-only."""
    sid = str(spreadsheet_id or "").strip()
    validate_target_sheet_id(sid, legacy_sheet_id=legacy_sheet_id)
    current_lists: Dict[str, Any] = {}
    try:
        vals = transport.get_values(sid, [f"'{TAB_SYSTEM_LISTS}'!A:Z"])
        current_lists = vals.get(f"'{TAB_SYSTEM_LISTS}'!A:Z", [])
    except Exception as exc:
        current_lists = []
        lists_error = str(exc)
    else:
        lists_error = ""
    validations: List[Dict[str, Any]] = []
    meta_error = ""
    if hasattr(transport, "get_validation_metadata"):
        try:
            validations = list(transport.get_validation_metadata(sid) or [])
        except Exception as exc:
            meta_error = str(exc)
    desired = {
        parent: list(subgenre_options_for_parent(parent))
        for parent in OWNER_TAXONOMY
    }
    return {
        "mode": "read_only_preview_no_mutation",
        "auto_action": "none_no_dropdown_write",
        "spreadsheet_id": sid,
        "generated_utc": utc_iso(),
        "user_defined_optional_not_a_gate": True,
        "taxonomy_version": "v3_owner_taxonomy_v2",
        "desired_parent_count": len(desired),
        "desired_subgenre_option_count": sum(len(v) for v in desired.values()),
        "desired_by_parent": desired,
        "current_system_lists_values": current_lists,
        "current_lists_error": lists_error,
        "current_subgenre_validations": validations,
        "validation_metadata_error": meta_error,
        "sync_supported": False,
        "note": "Preview only: existing Sheet setup owns validations/protected ranges; no dropdown or formatting write was attempted.",
    }


# ---------------------------------------------------------------------------
# Bounded production-batch Sheet workflow (V3.0.3.3)
# ---------------------------------------------------------------------------

MAX_SHEET_PRODUCTION_BATCH_ROWS = 50
SHEET_PRODUCTION_CHUNK_ROWS = 5
SHEET_PRODUCTION_PLAN_VERSION = "v3032_sheet_bounded_batch_1"


def _normalise_production_sheet_ids(
    exact_file_ids: Sequence[str], *, max_rows: int = MAX_SHEET_PRODUCTION_BATCH_ROWS,
) -> List[str]:
    if exact_file_ids is None:
        raise SheetControlHold("exact_file_ids_required")
    ids = [str(x).strip() for x in exact_file_ids]
    if not ids or any(not x for x in ids):
        raise SheetControlHold("exact_file_ids_empty")
    if len(ids) != len(set(ids)):
        raise SheetControlHold("exact_file_ids_duplicate")
    cap = min(int(max_rows or MAX_SHEET_PRODUCTION_BATCH_ROWS), MAX_SHEET_PRODUCTION_BATCH_ROWS)
    if len(ids) > cap:
        raise SheetControlHold(f"exact_file_ids_exceed_production_batch_cap:max_{cap}")
    return ids


def _production_sheet_chunks(ids: Sequence[str], chunk_size: int = SHEET_PRODUCTION_CHUNK_ROWS) -> List[List[str]]:
    size = max(1, min(int(chunk_size or SHEET_PRODUCTION_CHUNK_ROWS), SHEET_PRODUCTION_CHUNK_ROWS))
    return [list(ids[start:start + size]) for start in range(0, len(ids), size)]


def preview_sheet_production_batch(
    db: V3Database,
    transport: Any,
    spreadsheet_id: str,
    exact_file_ids: Sequence[str],
    *,
    legacy_sheet_id: str = LEGACY_SHEET_ID,
    max_rows: int = MAX_SHEET_PRODUCTION_BATCH_ROWS,
    chunk_size: int = SHEET_PRODUCTION_CHUNK_ROWS,
) -> Dict[str, Any]:
    """Read-only <=50-row Sheet preview as independently digest-bound <=5-row chunks."""
    sid = str(spreadsheet_id or "").strip()
    validate_target_sheet_id(sid, legacy_sheet_id=legacy_sheet_id)
    ids = _normalise_production_sheet_ids(exact_file_ids, max_rows=max_rows)
    chunks = _production_sheet_chunks(ids, chunk_size)
    chunk_plans: List[Dict[str, Any]] = []
    blocked_reasons: List[str] = []
    for idx, chunk_ids in enumerate(chunks):
        try:
            pv = preview_sheet_exact(
                db, transport, sid, chunk_ids, legacy_sheet_id=legacy_sheet_id,
                max_rows=len(chunk_ids),
            )
            public = _public_preview(pv)
            chunk_plans.append({
                "chunk_index": idx,
                "file_ids": list(chunk_ids),
                "plan_digest": public["plan_digest"],
                "preview": public,
                "blocked": bool(public.get("blocked")),
                "blocked_reasons": list(public.get("blocked_reasons") or []),
            })
            if public.get("blocked"):
                blocked_reasons.append(f"chunk_{idx}:" + ";".join(public.get("blocked_reasons") or ["blocked"]))
        except Exception as exc:
            chunk_plans.append({
                "chunk_index": idx,
                "file_ids": list(chunk_ids),
                "plan_digest": "",
                "blocked": True,
                "blocked_reasons": [str(exc)],
                "error": str(exc),
            })
            blocked_reasons.append(f"chunk_{idx}:{exc}")
    digest_input = {
        "schema": SHEET_PRODUCTION_PLAN_VERSION,
        "spreadsheet_id": sid,
        "ordered_file_ids": list(ids),
        "chunk_size": len(chunks[0]) if chunks else 0,
        "chunks": [
            {"chunk_index": c["chunk_index"], "file_ids": c["file_ids"], "plan_digest": c.get("plan_digest", "")}
            for c in chunk_plans
        ],
    }
    batch_digest = _digest(digest_input)
    blocked = bool(blocked_reasons)
    return {
        "schema": SHEET_PRODUCTION_PLAN_VERSION,
        "generated_utc": utc_iso(),
        "mode": "read_only_preview_no_mutation",
        "auto_action": "none_no_sheet_write",
        "spreadsheet_id": sid,
        "exact_file_ids": list(ids),
        "ordered_file_ids": list(ids),
        "max_rows": min(int(max_rows or MAX_SHEET_PRODUCTION_BATCH_ROWS), MAX_SHEET_PRODUCTION_BATCH_ROWS),
        "chunk_size": len(chunks[0]) if chunks else 0,
        "max_chunk_rows": SHEET_PRODUCTION_CHUNK_ROWS,
        "chunk_count": len(chunks),
        "chunks": chunk_plans,
        "chunk_digests": [c.get("plan_digest", "") for c in chunk_plans],
        "chunk_digest_map": {str(c["chunk_index"]): c.get("plan_digest", "") for c in chunk_plans},
        "batch_digest": batch_digest,
        "blocked": blocked,
        "blocked_reasons": sorted(set(blocked_reasons)),
        "rows_with_changes": sorted({
            str(fid) for c in chunk_plans for fid in ((c.get("preview") or {}).get("rows_with_changes") or [])
        }),
        "cell_count": sum(int((c.get("preview") or {}).get("cell_count") or 0) for c in chunk_plans),
        "note": "Each <=5-row chunk has an independent reviewed digest; no broad sync or appended rows are used.",
    }


def _resolve_reviewed_chunk_digests(chunk_digests: Any, chunks: Sequence[Sequence[str]]) -> List[str]:
    out: List[str] = []
    if isinstance(chunk_digests, Mapping):
        used: set = set()
        for idx, chunk in enumerate(chunks):
            keys = [
                str(idx), str(idx + 1), f"chunk_{idx}", f"chunk_{idx + 1}",
                ",".join(chunk), "|".join(chunk),
            ]
            found = None
            for key in keys:
                if key in chunk_digests:
                    found = key
                    break
            if found is None:
                raise SheetControlHold(f"chunk_digest_missing:{idx}")
            used.add(found)
            val = chunk_digests[found]
            if isinstance(val, Mapping):
                ids_claim = [str(x) for x in (val.get("file_ids") or [])]
                if ids_claim and ids_claim != list(chunk):
                    raise SheetControlHold(f"chunk_digest_file_ids_mismatch:{idx}")
                val = val.get("plan_digest") or ""
            digest = str(val or "").strip()
            if not digest:
                raise SheetControlHold(f"chunk_digest_empty:{idx}")
            out.append(digest)
        extra = sorted(set(chunk_digests.keys()) - used)
        if extra:
            raise SheetControlHold("unexpected_chunk_digest_keys:" + ",".join(str(x) for x in extra[:10]))
        return out
    if isinstance(chunk_digests, (list, tuple)):
        if len(chunk_digests) != len(chunks):
            raise SheetControlHold(f"chunk_digest_count_mismatch:{len(chunk_digests)}!={len(chunks)}")
        for idx, (chunk, item) in enumerate(zip(chunks, chunk_digests)):
            if isinstance(item, Mapping):
                ids_claim = [str(x) for x in (item.get("file_ids") or [])]
                if ids_claim and ids_claim != list(chunk):
                    raise SheetControlHold(f"chunk_digest_file_ids_mismatch:{idx}")
                item = item.get("plan_digest") or ""
            digest = str(item or "").strip()
            if not digest:
                raise SheetControlHold(f"chunk_digest_empty:{idx}")
            out.append(digest)
        return out
    raise SheetControlHold("chunk_digests_required_as_list_or_object")


def _verify_drive_db_verified(db: V3Database, ids: Sequence[str], drive_job_id: str = "") -> Dict[str, Any]:
    with db.reader() as conn:
        org_rows = {
            str(r["file_id"]): dict(r) for r in conn.execute(
                "SELECT o.file_id, o.physical_status, o.observed_path, o.desired_path, f.file_name, f.observed_path AS files_observed_path "
                "FROM organisation_state o LEFT JOIN files f USING(file_id) WHERE o.file_id IN (%s)" % ",".join("?" for _ in ids),
                tuple(ids),
            ).fetchall()
        }
        if drive_job_id:
            journal = {
                str(r["file_id"]): int(r["n"]) for r in conn.execute(
                    "SELECT file_id, COUNT(*) n FROM operation_journal WHERE job_id=? AND operation='move_file' "
                    "AND status='verified' AND file_id IN (%s) GROUP BY file_id" % ",".join("?" for _ in ids),
                    (drive_job_id, *ids),
                ).fetchall()
            }
        else:
            journal = {
                str(r["file_id"]): int(r["n"]) for r in conn.execute(
                    "SELECT file_id, COUNT(*) n FROM operation_journal WHERE operation='move_file' "
                    "AND status='verified' AND file_id IN (%s) GROUP BY file_id" % ",".join("?" for _ in ids),
                    tuple(ids),
                ).fetchall()
            }
    missing: List[str] = []
    path_mismatch: List[str] = []
    for fid in ids:
        row = org_rows.get(fid) or {}
        observed = str(row.get("observed_path") or "")
        desired = str(row.get("desired_path") or "")
        file_name = str(row.get("file_name") or "")
        if desired and file_name:
            path_ok = bool(observed) and observed == f"{desired}/{file_name}"
        elif file_name:
            path_ok = observed.endswith("/" + file_name) and "/" in observed
        else:
            path_ok = bool(observed) and "/" in observed
        if not path_ok:
            path_mismatch.append(fid)
        if str(row.get("physical_status") or "") not in ("verified", "moved") or not journal.get(fid) or not path_ok:
            missing.append(fid)
    return {
        "ok": not missing,
        "checked_file_ids": list(ids),
        "missing_or_unverified_file_ids": missing,
        "full_path_mismatch_file_ids": path_mismatch,
        "drive_job_id": drive_job_id,
    }


def sync_sheet_production_batch(
    db: V3Database,
    transport: Any,
    spreadsheet_id: str,
    chunk_digests: Any,
    exact_file_ids: Sequence[str],
    *,
    confirm: bool = False,
    legacy_sheet_id: str = LEGACY_SHEET_ID,
    max_rows: int = MAX_SHEET_PRODUCTION_BATCH_ROWS,
    chunk_size: int = SHEET_PRODUCTION_CHUNK_ROWS,
    drive_job_id: str = "",
    actor: str = "owner",
) -> Dict[str, Any]:
    """Apply reviewed <=5-row exact chunks fail-fast; close only when Drive+DB+Sheet verify."""
    if not confirm:
        raise SheetControlHold("sheet_sync_requires_explicit_confirmation")
    sid = str(spreadsheet_id or "").strip()
    validate_target_sheet_id(sid, legacy_sheet_id=legacy_sheet_id)
    ids = _normalise_production_sheet_ids(exact_file_ids, max_rows=max_rows)
    chunks = _production_sheet_chunks(ids, chunk_size)
    digests = _resolve_reviewed_chunk_digests(chunk_digests, chunks)
    drive_db = _verify_drive_db_verified(db, ids, drive_job_id=drive_job_id)
    if not drive_db["ok"]:
        raise SheetControlHold(
            "sheet_batch_requires_drive_db_verified_ids:" + ",".join(drive_db["missing_or_unverified_file_ids"])
        )
    chunk_receipts: List[Dict[str, Any]] = []
    sheet_verified_ids: List[str] = []
    remaining: List[str] = []
    ok_all = True
    for idx, (chunk_ids, digest) in enumerate(zip(chunks, digests)):
        try:
            res = sync_sheet_exact(
                db, transport, sid, digest, chunk_ids, confirm=True,
                legacy_sheet_id=legacy_sheet_id, max_rows=len(chunk_ids), actor=actor,
            )
            chunk_ok = bool(res.get("ok"))
            receipt = {
                "chunk_index": idx,
                "file_ids": list(chunk_ids),
                "plan_digest": digest,
                "status": res.get("status"),
                "ok": chunk_ok,
                "rows_changed": list(res.get("rows_changed") or []),
                "applied_cells_count": int(res.get("applied_cells_count") or 0),
                "readback_errors": list(res.get("readback_errors") or []),
                "result": res,
            }
            chunk_receipts.append(receipt)
            if chunk_ok:
                sheet_verified_ids.extend(chunk_ids)
            else:
                ok_all = False
                remaining = [fid for later in chunks[idx:] for fid in later]
                break
        except Exception as exc:
            ok_all = False
            chunk_receipts.append({
                "chunk_index": idx,
                "file_ids": list(chunk_ids),
                "plan_digest": digest,
                "status": "hold_or_error",
                "ok": False,
                "error": str(exc),
                "rows_changed": [],
                "applied_cells_count": 0,
                "readback_errors": [str(exc)],
            })
            remaining = [fid for later in chunks[idx:] for fid in later]
            break
    if ok_all:
        drive_recheck = _verify_drive_db_verified(db, ids, drive_job_id=drive_job_id)
        with db.reader() as conn:
            bad_outbox = sorted({
                str(r["file_id"]) for r in conn.execute(
                    "SELECT file_id FROM sync_outbox WHERE target_spreadsheet_id=? AND status<>'applied' "
                    "AND file_id IN (%s)" % ",".join("?" for _ in ids),
                    (sid, *ids),
                ).fetchall()
            })
        if not drive_recheck["ok"] or bad_outbox:
            ok_all = False
            remaining = sorted(set(drive_recheck["missing_or_unverified_file_ids"]) | set(bad_outbox))
        else:
            drive_recheck["bad_outbox_file_ids"] = bad_outbox
    else:
        drive_recheck = {"ok": False, "note": "sheet chunk failed before final recheck"}
    closed = bool(ok_all)
    return {
        "schema": SHEET_PRODUCTION_PLAN_VERSION,
        "generated_utc": utc_iso(),
        "status": "verified_batch_closed" if closed else "hold_or_partial",
        "ok": closed,
        "batch_closed": closed,
        "spreadsheet_id": sid,
        "exact_file_ids": list(ids),
        "ordered_file_ids": list(ids),
        "chunk_size": len(chunks[0]) if chunks else 0,
        "chunk_count": len(chunks),
        "chunk_digests": digests,
        "chunks": chunk_receipts,
        "applied_chunk_count": sum(1 for c in chunk_receipts if c.get("ok")),
        "sheet_verified_file_ids": sorted(sheet_verified_ids),
        "rows_changed": sorted({fid for c in chunk_receipts for fid in (c.get("rows_changed") or [])}),
        "applied_cells_count": sum(int(c.get("applied_cells_count") or 0) for c in chunk_receipts),
        "remaining_reconciliation_ids": [] if closed else sorted(set(remaining)),
        "drive_db_receipt": drive_db,
        "phase_receipts": {
            "drive_db_before": drive_db,
            "sheet_chunks": chunk_receipts,
            "drive_db_after": drive_recheck,
        },
        "auto_action": "none_no_drive_or_metadata_write",
        "note": "Batch is closed only when Drive, DB and all bounded Sheet chunks verify. No broad sync is called.",
    }


def production_sheet_preview_csv_rows(preview: Mapping[str, Any]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for chunk in preview.get("chunks") or []:
        pv = chunk.get("preview") or {}
        cells = pv.get("cells") or []
        if not cells:
            rows.append({
                "chunk_index": chunk.get("chunk_index", ""),
                "chunk_plan_digest": chunk.get("plan_digest", ""),
                "file_id": ",".join(chunk.get("file_ids") or []),
                "row": "", "key": "", "cell_range": "",
                "expected_before": "", "projected": "", "blocked": bool(chunk.get("blocked")),
                "blocked_reasons": ";".join(chunk.get("blocked_reasons") or []),
            })
            continue
        for cell in cells:
            rows.append({
                "chunk_index": chunk.get("chunk_index", ""),
                "chunk_plan_digest": chunk.get("plan_digest", ""),
                "file_id": cell.get("file_id", ""),
                "row": cell.get("row", ""),
                "key": cell.get("key", ""),
                "cell_range": cell.get("cell_range", ""),
                "expected_before": cell.get("expected_before", ""),
                "projected": cell.get("projected", ""),
                "blocked": bool(chunk.get("blocked")),
                "blocked_reasons": ";".join(chunk.get("blocked_reasons") or []),
            })
    return rows
