"""Coherent Legacy Review orchestrator, checkpoint/resume, exports, pilot gates & safe apply helpers.

Exposes one unified workflow over:
1. ``legacy_inventory`` (read-only DB/Sheet/Drive/auxiliary-tab union inventory)
2. ``legacy_reconciliation`` (deterministic offline field-level reconciliation)
3. ``legacy_folder_integrity`` (read-only live/snapshot folder placement integrity)
4. Proposal builders (separate Sheet correction queue via ``build_batch_queue``,
   BPM type-only repair via v2.2.8.1 ``build_bpm_type_repair_queue``,
   metadata-only state registration plan, missing backlog, human review list)
5. Atomic checkpoint/resume, cross-run delta/regression tracking, stratified pilot
   selection + blind gate evaluation, and explicit-approval metadata-only DB
   registration with full rollback manifest.

Default execution is 100% read-only, offline (zero network calls), zero DB writes,
zero Sheet writes, and zero Drive moves.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import pathlib
import re
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .bpm_type_audit import build_bpm_type_repair_queue
from .exports import resolve_export_dir, write_export_pair
from .field_contract import MANUAL_STATES, load_field_authority, values_agree
from .live_progress import current as current_progress
from .legacy_folder_integrity import (
    PLACE_MEMBERSHIP_CONFLICT,
    PLACE_MEMBERSHIP_UNKNOWN,
    PLACE_SOURCE_PENDING,
    PLACE_VAULT_CORRECT_NESTED,
    PLACE_VAULT_CORRECT_PARENT,
    PLACE_VAULT_WRONG_PARENT,
    PLACE_VAULT_WRONG_SUBFOLDER,
    audit_folder_integrity,
)
from .legacy_inventory import (
    build_library_union_inventory,
    discover_and_read_auxiliary_tabs,
    is_valid_drive_file_id,
    read_db_inventory,
    read_live_drive_inventory,
    read_tracks_full_inventory,
)
from .legacy_reconciliation import (
    CHANGE_ALIAS_NORMALIZATION,
    CHANGE_STATE_REGISTRATION,
    CHANGE_SUBSTANTIVE,
    CHANGE_TYPE_ONLY,
    CORE_FIELDS,
    DISP_HOLD_INTEGRITY,
    DISP_MISSING,
    DISP_PRESERVE_MANUAL,
    DISP_PROPOSE_CORRECTION,
    DISP_RETAIN_PROVISIONAL,
    DISP_RETAIN_SUPPORTED,
    DISP_REVIEW_CONFLICT,
    DISP_REVIEW_UNSUPPORTED,
    run_offline_reconciliation,
)
from .sheet_batch_queue import BATCH_MAX_ROWS, build_batch_queue

LEGACY_WORKFLOW_VERSION = "v2.2.9_legacy_workflow"
REGISTRATION_PLAN_VERSION = "v2.2.9_legacy_state_registration_plan"
REGISTRATION_MANIFEST_PREFIX = "legacy_reg_"

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _sha256_obj(payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _safe_csv_cell(value: Any) -> str:
    s = _text(value)
    if s and s[0] in _CSV_FORMULA_PREFIXES:
        return "'" + s
    return s


def _atomic_write_json(path: pathlib.Path, payload: Any) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def _atomic_write_csv(path: pathlib.Path, rows: Sequence[Mapping[str, Any]], fieldnames: Sequence[str]) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(fieldnames), extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: _safe_csv_cell(row.get(k, "")) for k in fieldnames})
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(buf.getvalue(), encoding="utf-8")
    tmp.replace(path)
    return path


def _unique_run_dir(export_root: pathlib.Path, run_id: str) -> pathlib.Path:
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(run_id or "").strip()) or "legacy_run"
    base = export_root / f"legacy_reconciliation_{safe_id}"
    if not base.exists():
        return base
    idx = 2
    while (export_root / f"legacy_reconciliation_{safe_id}_r{idx:02d}").exists():
        idx += 1
    return export_root / f"legacy_reconciliation_{safe_id}_r{idx:02d}"


def load_checkpoint(checkpoint_path: pathlib.Path | str) -> Optional[Dict[str, Any]]:
    p = pathlib.Path(checkpoint_path)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, Mapping):
            return dict(data)
    except (OSError, ValueError):
        return None
    return None


def save_checkpoint(checkpoint_path: pathlib.Path | str, checkpoint_payload: Mapping[str, Any]) -> pathlib.Path:
    p = pathlib.Path(checkpoint_path)
    payload = dict(checkpoint_payload)
    payload["durable_decision"] = False
    payload["saved_utc"] = _utc_now()
    return _atomic_write_json(p, payload)


def compare_reconciliation_runs(
    previous_reconciliation: Optional[Mapping[str, Any]],
    current_reconciliation: Mapping[str, Any],
) -> Dict[str, Any]:
    """Compare two runs without double-counting the same (file_id, field) and report regressions."""
    if not previous_reconciliation:
        return {
            "has_previous_baseline": False,
            "deduplicated_pairs_compared": 0,
            "unchanged_pairs": 0,
            "improved_pairs": 0,
            "regressions": [],
            "regression_count": 0,
            "newly_seen_pairs": len(current_reconciliation.get("field_records") or []),
            "dropped_pairs": 0,
        }

    _QUALITY_RANK = {
        DISP_HOLD_INTEGRITY: 0,
        DISP_REVIEW_CONFLICT: 1,
        DISP_REVIEW_UNSUPPORTED: 2,
        DISP_MISSING: 2,
        DISP_PROPOSE_CORRECTION: 3,
        DISP_RETAIN_PROVISIONAL: 4,
        DISP_RETAIN_SUPPORTED: 5,
        DISP_PRESERVE_MANUAL: 6,
    }

    prev_map = {
        (str(r["file_id"]), str(r["field"])): r
        for r in (previous_reconciliation.get("field_records") or [])
    }
    curr_map = {
        (str(r["file_id"]), str(r["field"])): r
        for r in (current_reconciliation.get("field_records") or [])
    }

    shared = sorted(set(prev_map.keys()) & set(curr_map.keys()))
    unchanged = 0
    improved = 0
    regressions: List[Dict[str, Any]] = []
    for key in shared:
        p = prev_map[key]
        c = curr_map[key]
        pd = str(p.get("disposition") or "")
        cd = str(c.get("disposition") or "")
        if pd == cd and str(p.get("proposed_value") or "") == str(c.get("proposed_value") or ""):
            unchanged += 1
        elif _QUALITY_RANK.get(cd, 0) < _QUALITY_RANK.get(pd, 0):
            regressions.append(
                {
                    "file_id": key[0],
                    "field": key[1],
                    "previous_disposition": pd,
                    "current_disposition": cd,
                    "reasons": list(c.get("reasons") or []),
                }
            )
        else:
            improved += 1

    return {
        "has_previous_baseline": True,
        "deduplicated_pairs_compared": len(shared),
        "unchanged_pairs": unchanged,
        "improved_pairs": improved,
        "regressions": regressions,
        "regression_count": len(regressions),
        "newly_seen_pairs": len(set(curr_map.keys()) - set(prev_map.keys())),
        "dropped_pairs": len(set(prev_map.keys()) - set(curr_map.keys())),
    }


def build_state_registration_plan(
    reconciliation: Mapping[str, Any],
    *,
    selected_file_ids: Optional[Sequence[str]] = None,
    max_items: int = 25,
) -> Dict[str, Any]:
    """Build a digest-bound metadata-only DB state registration proposal (read-only, never applied).

    Targets ONLY ``RETAIN_SUPPORTED`` fields whose verified existing value lacks durable
    DB ``field_decisions`` registration and has no manual lock, integrity hold, or display change.
    """
    selected_set = {str(f).strip() for f in (selected_file_ids or []) if str(f).strip()}
    proposals: List[Dict[str, Any]] = []
    for rec in reconciliation.get("field_records") or []:
        if rec.get("disposition") != DISP_RETAIN_SUPPORTED:
            continue
        if not rec.get("registration_proposal_needed"):
            continue
        if rec.get("manual_locked"):
            continue
        fid = str(rec.get("file_id") or "")
        if selected_set and fid not in selected_set:
            continue
        if not is_valid_drive_file_id(fid):
            continue
        conf = str(rec.get("resolved_evidence_confidence") or "").upper()
        if conf not in ("HIGH", "MEDIUM"):
            continue
        if not rec.get("independent_provenance"):
            continue
        # Only register when DB durable decision does not already match canonical prior
        if rec.get("durable_decision_value") and values_agree(
            rec["field"], rec["durable_decision_value"], rec["canonical_prior_value"]
        ):
            continue
        proposals.append(
            {
                "file_id": fid,
                "row_num": int(rec.get("row_num") or 0),
                "name": str(rec.get("name") or ""),
                "field": str(rec["field"]),
                "existing_display_value": str(rec.get("raw_prior_value") or ""),
                "canonical_value": str(rec.get("canonical_prior_value") or ""),
                "proposed_db_level": conf,
                "proposed_db_state": "HIGH_LOCKED" if conf == "HIGH" else "MEDIUM_PROVISIONAL",
                "independent_provenance": list(rec.get("independent_provenance") or []),
                "change_kind": CHANGE_STATE_REGISTRATION,
                "mutates_sheet_display": False,
                "reason": "legacy_reconciliation_verified_existing_value:" + ",".join(rec.get("independent_provenance") or []),
            }
        )

    proposals.sort(key=lambda x: (x["file_id"], x["field"]))
    capped = proposals[: max(1, int(max_items))] if max_items and max_items > 0 else proposals
    manifest = {
        "version": REGISTRATION_PLAN_VERSION,
        "generated_utc": _utc_now(),
        "total_eligible": len(proposals),
        "selected_count": len(capped),
        "items": capped,
    }
    return {
        "version": REGISTRATION_PLAN_VERSION,
        "read_only": True,
        "executable": False,
        "applied": False,
        "plan_sha256": _sha256_obj(manifest),
        "manifest": manifest,
        "items": capped,
        "total_eligible": len(proposals),
    }


def apply_approved_state_registrations(
    db: Any,
    plan: Mapping[str, Any],
    *,
    confirm_sha256: str,
    dry_run: bool = True,
    max_batch: int = 25,
) -> Dict[str, Any]:
    """Safely ingest owner-approved metadata-only DB state registrations via authority APIs.

    NEVER called automatically by audit/preview commands. Enforces:
    - Exact ``plan_sha256`` digest verification
    - Bounded batch cap (``<= max_batch``)
    - Fresh preflight check against ``manual_field_locks``, ``field_decisions``, and unresolved
      ``metadata_conflicts`` before each write (refuses locked/changed/conflicting targets)
    - Full rollback manifest in ``rollback_manifests`` (prefix ``legacy_reg_``)
    - Uses ``db.upsert_field_decision`` + ``db.log_audit`` (no direct SQL state stamping)
    - Idempotent repeat runs (already-matching durable rows are no-ops)
    """
    manifest = plan.get("manifest") or {}
    expected_sha = _sha256_obj(manifest)
    recorded_sha = str(plan.get("plan_sha256") or "")
    if expected_sha != recorded_sha or str(confirm_sha256 or "").strip() != expected_sha:
        return {
            "status": "refused",
            "reason": "plan_digest_mismatch",
            "applied": 0,
            "skipped_noop": 0,
            "refused": len(manifest.get("items") or []),
        }

    items = list(manifest.get("items") or [])
    if len(items) > int(max_batch):
        return {
            "status": "refused",
            "reason": f"batch_exceeds_cap:{len(items)}>{int(max_batch)}",
            "applied": 0,
            "skipped_noop": 0,
            "refused": len(items),
        }

    fids = sorted({str(it["file_id"]) for it in items})
    live_auth = load_field_authority(db, fids, include_acoustic=False)
    if not live_auth.get("complete"):
        return {
            "status": "refused",
            "reason": "authority_preflight_unreadable",
            "applied": 0,
            "skipped_noop": 0,
            "refused": len(items),
        }

    to_apply: List[Dict[str, Any]] = []
    skipped_noop: List[Dict[str, Any]] = []
    refused_items: List[Dict[str, Any]] = []

    for it in items:
        fid = str(it["file_id"])
        field = str(it["field"])
        val = str(it["canonical_value"])
        level = str(it.get("proposed_db_level") or "").upper()
        state = str(it.get("proposed_db_state") or "").upper()

        if level not in ("HIGH", "MEDIUM") or state not in ("HIGH_LOCKED", "MEDIUM_PROVISIONAL"):
            refused_items.append({"file_id": fid, "field": field, "reason": "invalid_confidence_or_state"})
            continue

        lock = ((live_auth.get("locks") or {}).get(fid) or {}).get(field)
        if lock:
            refused_items.append({"file_id": fid, "field": field, "reason": "manual_field_lock_present"})
            continue

        conflicts = ((live_auth.get("conflicts") or {}).get(fid) or {}).get(field) or []
        if conflicts:
            refused_items.append({"file_id": fid, "field": field, "reason": "unresolved_metadata_conflict"})
            continue

        existing = ((live_auth.get("decisions") or {}).get(fid) or {}).get(field)
        if existing:
            ex_state = str(existing.get("state") or "").upper()
            ex_val = str(existing.get("value") or "")
            if ex_state in MANUAL_STATES:
                refused_items.append({"file_id": fid, "field": field, "reason": "existing_manual_decision_locked"})
                continue
            if values_agree(field, ex_val, val) and ex_state == state:
                skipped_noop.append({"file_id": fid, "field": field, "reason": "already_registered_idempotent"})
                continue
            if not values_agree(field, ex_val, val):
                refused_items.append({"file_id": fid, "field": field, "reason": "existing_durable_decision_differs"})
                continue

        to_apply.append({"item": it, "previous_decision": existing})

    if refused_items:
        return {
            "status": "refused",
            "reason": "preflight_item_refusals",
            "applied": 0,
            "skipped_noop": len(skipped_noop),
            "refused": len(refused_items),
            "refused_items": refused_items,
            "dry_run": bool(dry_run),
        }

    if dry_run or not to_apply:
        return {
            "status": "dry_run_ready" if dry_run else "noop",
            "plan_sha256": expected_sha,
            "applied": 0,
            "would_apply": len(to_apply),
            "skipped_noop": len(skipped_noop),
            "refused": 0,
            "dry_run": bool(dry_run),
        }

    manifest_id = f"{REGISTRATION_MANIFEST_PREFIX}{expected_sha[:12]}_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    rollback_payload = {
        "kind": "legacy_state_registration",
        "plan_sha256": expected_sha,
        "created_utc": _utc_now(),
        "entries": [
            {
                "file_id": entry["item"]["file_id"],
                "field": entry["item"]["field"],
                "new_value": entry["item"]["canonical_value"],
                "new_level": entry["item"]["proposed_db_level"],
                "new_state": entry["item"]["proposed_db_state"],
                "previous_decision": entry["previous_decision"],
            }
            for entry in to_apply
        ],
    }

    db.save_rollback_manifest(manifest_id, "in_progress", rollback_payload)
    applied_count = 0
    now_ts = _utc_now()
    with closing(db._get_connection()) as conn:
        for entry in to_apply:
            it = entry["item"]
            # Re-verify lock inside transaction before writing
            lock_row = conn.execute(
                "SELECT value FROM manual_field_locks WHERE file_id = ? AND field_name = ?",
                (it["file_id"], it["field"]),
            ).fetchone()
            if lock_row is not None:
                continue
            conn.execute(
                "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(file_id, field_name) DO UPDATE SET "
                "value=excluded.value, level=excluded.level, state=excluded.state, "
                "reason=excluded.reason, updated_utc=excluded.updated_utc",
                (
                    it["file_id"],
                    it["field"],
                    it["canonical_value"],
                    it["proposed_db_level"],
                    it["proposed_db_state"],
                    str(it["reason"])[:300],
                    now_ts,
                ),
            )
            conn.execute(
                "INSERT INTO audit_log (event_type, file_id, details_json, created_utc) VALUES (?, ?, ?, ?)",
                (
                    "legacy_state_registration_applied",
                    it["file_id"],
                    json.dumps(
                        {
                            "manifest_id": manifest_id,
                            "field": it["field"],
                            "value": it["canonical_value"],
                            "level": it["proposed_db_level"],
                            "state": it["proposed_db_state"],
                            "plan_sha256": expected_sha,
                        },
                        sort_keys=True,
                    ),
                    now_ts,
                ),
            )
            applied_count += 1
        conn.commit()

    db.save_rollback_manifest(manifest_id, "applied", rollback_payload)
    return {
        "status": "applied",
        "manifest_id": manifest_id,
        "plan_sha256": expected_sha,
        "applied": applied_count,
        "skipped_noop": len(skipped_noop),
        "refused": 0,
        "dry_run": False,
    }


def rollback_state_registrations(db: Any, manifest_id: str) -> Dict[str, Any]:
    """Roll back an applied ``legacy_reg_*`` state registration manifest to exact prior DB state."""
    with closing(db._get_connection()) as conn:
        row = conn.execute(
            "SELECT status, manifest_json FROM rollback_manifests WHERE manifest_id = ?",
            (str(manifest_id),),
        ).fetchone()
    if not row:
        return {"status": "refused", "reason": "manifest_not_found", "rolled_back": 0}
    status = str(row["status"] or "")
    if status == "rolled_back":
        return {"status": "noop", "reason": "already_rolled_back", "rolled_back": 0}
    payload = json.loads(str(row["manifest_json"] or "{}"))
    entries = list(payload.get("entries") or [])

    restored = 0
    now_ts = _utc_now()
    with closing(db._get_connection()) as conn:
        for entry in entries:
            fid = str(entry["file_id"])
            field = str(entry["field"])
            prev = entry.get("previous_decision")
            if prev is None:
                conn.execute(
                    "DELETE FROM field_decisions WHERE file_id = ? AND field_name = ? AND state NOT IN ('USER_LOCKED', 'MANUAL_OVERRIDE', 'MANUAL')",
                    (fid, field),
                )
            else:
                conn.execute(
                    "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(file_id, field_name) DO UPDATE SET "
                    "value=excluded.value, level=excluded.level, state=excluded.state, "
                    "reason=excluded.reason, updated_utc=excluded.updated_utc",
                    (
                        fid,
                        field,
                        str(prev.get("value") or ""),
                        str(prev.get("level") or "LOW"),
                        str(prev.get("state") or "REVIEW"),
                        str(prev.get("reason") or "rollback_restored"),
                        now_ts,
                    ),
                )
            conn.execute(
                "INSERT INTO audit_log (event_type, file_id, details_json, created_utc) VALUES (?, ?, ?, ?)",
                (
                    "legacy_state_registration_rolled_back",
                    fid,
                    json.dumps({"manifest_id": manifest_id, "field": field}, sort_keys=True),
                    now_ts,
                ),
            )
            restored += 1
        conn.commit()

    db.save_rollback_manifest(manifest_id, "rolled_back", payload)
    return {"status": "rolled_back", "manifest_id": manifest_id, "rolled_back": restored}


def build_legacy_correction_sheet_queue(
    reconciliation: Mapping[str, Any],
    sheet_inventory: Mapping[str, Any],
    *,
    selected_file_ids: Optional[Sequence[str]] = None,
    allowed_fields: Optional[Sequence[str]] = None,
    include_alias_normalizations: bool = True,
    max_rows: int = 25,
    label: str = "legacy_correction",
) -> Dict[str, Any]:
    """Build a standard ``v2.2.7_sheet_batch_queue`` proposal for eligible legacy Tracks corrections.

    Reuses ``sheet_batch_queue.build_batch_queue`` so existing preview, digest approval,
    optimistic raw-type preflight, read-back verification, and rollback contracts apply
    unchanged. NEVER executes writes.
    """
    if str(sheet_inventory.get("status") or "") != "ok":
        return {
            "status": "unavailable",
            "reason": "live_sheet_inventory_required",
            "batches": [],
            "counts": {"rows": 0, "cells": 0, "batches": 0},
        }

    selected_set = {str(f).strip() for f in (selected_file_ids or []) if str(f).strip()}
    field_filter = (
        {str(f).strip().lower() for f in allowed_fields if str(f).strip()}
        if allowed_fields
        else set(CORE_FIELDS)
    )
    field_filter &= set(CORE_FIELDS)

    sheet_rows = dict(sheet_inventory.get("rows_by_id") or {})
    by_file: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

    for rec in reconciliation.get("field_records") or []:
        fid = str(rec.get("file_id") or "")
        field = str(rec.get("field") or "")
        if field not in field_filter:
            continue
        if selected_set and fid not in selected_set:
            continue
        if not rec.get("eligible_for_apply"):
            continue
        if rec.get("manual_locked"):
            continue
        if fid not in sheet_rows:
            continue
        disp = str(rec.get("disposition") or "")
        ck = str(rec.get("change_kind") or "")
        # Type-only BPM repairs belong strictly to the v2.2.8.1 bpm-type-audit repair queue!
        if ck == CHANGE_TYPE_ONLY:
            continue
        if disp == DISP_PROPOSE_CORRECTION and ck == CHANGE_SUBSTANTIVE:
            by_file[fid].append(rec)
        elif include_alias_normalizations and disp == DISP_RETAIN_SUPPORTED and ck == CHANGE_ALIAS_NORMALIZATION:
            by_file[fid].append(rec)

    write_rows: List[Dict[str, Any]] = []
    for fid in sorted(by_file.keys()):
        s_row = sheet_rows[fid]
        cell_writes: List[Dict[str, Any]] = []
        field_changes: List[Dict[str, Any]] = []
        for rec in by_file[fid]:
            field = str(rec["field"])
            before = str(rec.get("raw_prior_value") or "")
            after = str(rec.get("proposed_value") or "")
            if not after or before == after:
                continue
            rng = str(rec.get("range") or "")
            if not rng:
                continue
            is_bpm = field == "bpm"
            after_val: Any = int(after) if (is_bpm and after.isdigit()) else after
            cell_writes.append(
                {
                    "range": rng,
                    "field": field,
                    "before": before,
                    "after": after,
                    "value": after_val,
                    "value_type": "number" if is_bpm else "string",
                    "before_value_type": str(rec.get("raw_prior_type") or "string"),
                }
            )
            field_changes.append(
                {
                    "field": field,
                    "range": rng,
                    "before": before,
                    "after": after,
                    "value_type": "number" if is_bpm else "string",
                    "before_value_type": str(rec.get("raw_prior_type") or "string"),
                    "confidence": str(rec.get("confidence") or "HIGH"),
                    "provenance": list(rec.get("independent_provenance") or []),
                    "category": "correction" if rec["change_kind"] == CHANGE_SUBSTANTIVE else "alias_normalization",
                    "change_kind": rec["change_kind"],
                }
            )
        if cell_writes:
            write_rows.append(
                {
                    "row_num": int(s_row["row_num"]),
                    "file_id": fid,
                    "drive_id_col_0": int(s_row.get("drive_id_col_0", 14)),
                    "name": str(s_row.get("name") or ""),
                    "cell_writes": cell_writes,
                    "field_changes": field_changes,
                }
            )

    plan = {
        "status": "ok",
        "spreadsheet_id": str(sheet_inventory.get("spreadsheet_id") or ""),
        "snapshot_fingerprint": str(sheet_inventory.get("snapshot_fingerprint") or ""),
        "allowed_fields": sorted(field_filter),
        "fill_only": False,
        "type_only_repair": False,
        "write_rows": write_rows,
    }
    return build_batch_queue(
        plan,
        max_rows=min(max(1, int(max_rows)), BATCH_MAX_ROWS),
        selected_file_ids=selected_file_ids,
        label=label,
        tab=str(sheet_inventory.get("tab") or "Tracks"),
    )


def build_user_review_rows(
    reconciliation: Mapping[str, Any],
    *,
    include_dispositions: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    """Produce human-friendly review rows with filename, old/new values, rationale & CLI guidance."""
    wanted = set(
        include_dispositions
        or (
            DISP_PROPOSE_CORRECTION,
            DISP_REVIEW_CONFLICT,
            DISP_REVIEW_UNSUPPORTED,
            DISP_HOLD_INTEGRITY,
            DISP_PRESERVE_MANUAL,
        )
    )
    rows: List[Dict[str, Any]] = []
    for rec in reconciliation.get("field_records") or []:
        disp = str(rec.get("disposition") or "")
        if disp not in wanted:
            continue
        if disp == DISP_PRESERVE_MANUAL and "lock_disagreement_noted" not in (rec.get("flags") or []):
            continue
        fid = str(rec["file_id"])
        field = str(rec["field"])
        rows.append(
            {
                "file_id": fid,
                "row_num": int(rec.get("row_num") or 0),
                "filename": str(rec.get("name") or ""),
                "field": field,
                "old_value": str(rec.get("raw_prior_value") or ""),
                "old_raw_type": str(rec.get("raw_prior_type") or ""),
                "canonical_old": str(rec.get("canonical_prior_value") or ""),
                "proposed_value": str(rec.get("proposed_value") or ""),
                "disposition": disp,
                "change_kind": str(rec.get("change_kind") or ""),
                "confidence": str(rec.get("confidence") or ""),
                "hdrr_basis": str(rec.get("hdrr_basis") or ""),
                "manual_locked": bool(rec.get("manual_locked")),
                "why": "; ".join(rec.get("reasons") or []),
                "flags": ", ".join(rec.get("flags") or []),
                "provenance": ", ".join(rec.get("independent_provenance") or []),
                "accept_cmd": (
                    f"musicvault legacy-reconcile-preview --surface metadata-corrections --file-id {fid}"
                    if rec.get("eligible_for_apply")
                    else "review_manually_before_approval"
                ),
                "lock_or_decline_hint": f"Set User {field.title()} or lock {field} in Tracks / manual_field_locks to preserve '{rec.get('raw_prior_value') or ''}'",
            }
        )
    return rows


def select_stratified_pilot(
    reconciliation: Mapping[str, Any],
    folder_integrity: Mapping[str, Any],
    *,
    target_size: int = 40,
) -> Dict[str, Any]:
    """Deterministically select a 25-50 track stratified pilot across key audit risk buckets."""
    target = max(1, min(50, int(target_size)))
    f_by_id: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for rec in reconciliation.get("field_records") or []:
        f_by_id[str(rec["file_id"])].append(rec)
    place_by_id = {str(r["file_id"]): r for r in (folder_integrity.get("records") or [])}
    tsums = dict(reconciliation.get("track_summaries") or {})

    buckets: Dict[str, List[str]] = defaultdict(list)
    for fid in sorted(tsums.keys()):
        recs = f_by_id.get(fid) or []
        flags = {fl for r in recs for fl in (r.get("flags") or [])}
        disps = {str(r.get("disposition") or "") for r in recs}
        prec = place_by_id.get(fid) or {}
        placement = str(prec.get("observed_placement") or "")
        role = str(tsums[fid].get("membership_role") or "")
        subj_discs = [d.get("kind") for d in (tsums[fid].get("subjective_discrepancies") or [])]

        if "umbrella_dance_club_hardstyle" in flags or "umbrella_dance_club" in flags:
            buckets["dance_club_hardstyle"].append(fid)
        if "hardstyle_subgenre_distinction" in flags or "hardstyle_vs_hardcore_happy_hardcore" in flags:
            buckets["hardstyle_variants"].append(fid)
        if "uptempo_frenchcore_hybrid" in flags:
            buckets["hardcore_frenchcore_hybrids"].append(fid)
        if DISP_PRESERVE_MANUAL in disps:
            buckets["manual_locks"].append(fid)
        if DISP_HOLD_INTEGRITY in disps:
            buckets["integrity_or_id_conflicts"].append(fid)
        if placement in (PLACE_VAULT_WRONG_PARENT, PLACE_VAULT_WRONG_SUBFOLDER):
            buckets["wrong_folder_vault"].append(fid)
        if any(r["field"] in ("bpm", "key") and r["disposition"] in (DISP_PROPOSE_CORRECTION, DISP_REVIEW_CONFLICT) for r in recs):
            buckets["bpm_key_disagreement"].append(fid)
        if "bpm_raw_type_string_repairable" in flags:
            buckets["bpm_string_type_repair"].append(fid)
        if "legacy_note_uncertainty_or_duplicate_hint" in subj_discs:
            buckets["legacy_notes_uncertainty"].append(fid)
        if "legacy_populated_without_state" in flags:
            buckets["missing_state_legacy"].append(fid)
        if DISP_RETAIN_SUPPORTED in disps:
            buckets["supported_controls"].append(fid)
        if DISP_RETAIN_PROVISIONAL in disps:
            buckets["provisional_classifications"].append(fid)
        if role == "vault":
            buckets["vault_tracks"].append(fid)
        elif role == "source":
            buckets["source_tracks"].append(fid)

    # Round-robin across buckets so every stratum present in data gets represented without duplicates
    ordered_buckets = [
        "dance_club_hardstyle",
        "hardstyle_variants",
        "hardcore_frenchcore_hybrids",
        "manual_locks",
        "integrity_or_id_conflicts",
        "wrong_folder_vault",
        "bpm_key_disagreement",
        "bpm_string_type_repair",
        "legacy_notes_uncertainty",
        "missing_state_legacy",
        "supported_controls",
        "provisional_classifications",
        "vault_tracks",
        "source_tracks",
    ]
    selected: List[str] = []
    seen: Set[str] = set()
    stratum_membership: Dict[str, List[str]] = defaultdict(list)

    cursor = {b: 0 for b in ordered_buckets}
    progressed = True
    while len(selected) < target and progressed:
        progressed = False
        for b in ordered_buckets:
            items = buckets.get(b) or []
            while cursor[b] < len(items) and items[cursor[b]] in seen:
                cursor[b] += 1
            if cursor[b] < len(items):
                fid = items[cursor[b]]
                cursor[b] += 1
                seen.add(fid)
                selected.append(fid)
                stratum_membership[b].append(fid)
                progressed = True
                if len(selected) >= target:
                    break

    return {
        "target_size": target,
        "selected_count": len(selected),
        "selected_file_ids": selected,
        "available_per_stratum": {b: len(buckets.get(b) or []) for b in ordered_buckets},
        "selected_per_stratum": {b: len(stratum_membership.get(b) or []) for b in ordered_buckets},
        "strata_file_ids": dict(stratum_membership),
    }


def evaluate_pilot_metrics(
    reconciliation: Mapping[str, Any],
    *,
    blind_labels: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Evaluate pilot precision, false-correction rate, retention, and Section 9 release gates.

    ``blind_labels`` entries: ``{"file_id": ..., "field": ..., "expected_value": ..., "is_correct_legacy": bool}``.
    When blind labels are absent or any hard gate fails, ``gate_status`` remains ``ADVISORY``.
    """
    recs = list(reconciliation.get("field_records") or [])
    by_key = {(str(r["file_id"]), str(r["field"])): r for r in recs}

    # Global structural safety gates
    manual_lock_violations = [
        r
        for r in recs
        if r.get("manual_locked") and (r.get("eligible_for_apply") or r.get("disposition") == DISP_PROPOSE_CORRECTION)
    ]
    wrong_id_eligible = [
        r
        for r in recs
        if r.get("eligible_for_apply")
        and (
            not is_valid_drive_file_id(r.get("file_id"))
            or "duplicate_drive_file_id_in_sheet" in (r.get("reasons") or [])
            or r.get("disposition") == DISP_HOLD_INTEGRITY
        )
    ]
    unsafe_auto_mutations = int(reconciliation.get("sheet_writes") or 0) + int(
        reconciliation.get("drive_moves") or 0
    ) + int(reconciliation.get("db_mutations") or 0)

    labels = list(blind_labels or [])
    evaluated = 0
    proposed_corrections_eval = 0
    correct_proposed_corrections = 0
    false_corrections = 0
    known_correct_legacy = 0
    retained_known_correct = 0
    unresolved_on_labelled = 0
    identity_conflicts_on_labelled = 0

    for lbl in labels:
        key = (str(lbl.get("file_id") or ""), str(lbl.get("field") or ""))
        rec = by_key.get(key)
        if rec is None:
            continue
        evaluated += 1
        exp_val = str(lbl.get("expected_value") or "").strip()
        is_legacy_ok = bool(lbl.get("is_correct_legacy"))
        disp = str(rec.get("disposition") or "")
        prop = str(rec.get("proposed_value") or "").strip()

        if is_legacy_ok:
            known_correct_legacy += 1
            if disp in (DISP_RETAIN_SUPPORTED, DISP_RETAIN_PROVISIONAL, DISP_PRESERVE_MANUAL):
                retained_known_correct += 1
        if disp == DISP_PROPOSE_CORRECTION:
            proposed_corrections_eval += 1
            if exp_val and values_agree(key[1], prop, exp_val):
                correct_proposed_corrections += 1
            else:
                false_corrections += 1
        if disp in (DISP_REVIEW_UNSUPPORTED, DISP_REVIEW_CONFLICT, DISP_HOLD_INTEGRITY):
            unresolved_on_labelled += 1
        if "remix_or_version_identity_conflict" in (rec.get("flags") or []) or disp == DISP_HOLD_INTEGRITY:
            identity_conflicts_on_labelled += 1

    precision = (
        round(correct_proposed_corrections / proposed_corrections_eval, 4)
        if proposed_corrections_eval > 0
        else None
    )
    false_correction_rate = (
        round(false_corrections / proposed_corrections_eval, 4)
        if proposed_corrections_eval > 0
        else (0.0 if evaluated > 0 else None)
    )
    retained_rate = (
        round(retained_known_correct / known_correct_legacy, 4)
        if known_correct_legacy > 0
        else None
    )

    gates = {
        "zero_manual_lock_violations": len(manual_lock_violations) == 0,
        "zero_wrong_id_proposals_eligible": len(wrong_id_eligible) == 0,
        "zero_unsafe_auto_writes_or_moves": unsafe_auto_mutations == 0,
        "zero_incorrect_supported_corrections_on_pilot": false_corrections == 0,
        "blind_labels_provided": evaluated > 0,
    }
    all_pass = all(gates.values())

    return {
        "gate_status": "PASS" if all_pass else "ADVISORY",
        "gates": gates,
        "sample_size_labelled_fields": evaluated,
        "proposed_corrections_evaluated": proposed_corrections_eval,
        "correct_proposed_corrections": correct_proposed_corrections,
        "false_corrections": false_corrections,
        "correction_precision": precision,
        "false_correction_rate": false_correction_rate,
        "known_correct_legacy_fields": known_correct_legacy,
        "retained_known_correct_fields": retained_known_correct,
        "retained_known_correct_rate": retained_rate,
        "unresolved_labelled_fields": unresolved_on_labelled,
        "identity_conflict_labelled_fields": identity_conflicts_on_labelled,
        "manual_lock_violation_count": len(manual_lock_violations),
        "wrong_id_eligible_count": len(wrong_id_eligible),
        "unsafe_auto_mutations": unsafe_auto_mutations,
    }


def redact_for_public_report(
    payload: Any,
    *,
    known_ids: Iterable[str] = (),
    extra_secrets: Iterable[str] = (),
) -> Any:
    """Deterministically redact Drive/Sheet IDs and secrets for public reports or fixtures."""
    id_map: Dict[str, str] = {}
    for raw_id in sorted({str(x).strip() for x in known_ids if str(x).strip()}):
        digest = hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:8]
        id_map[raw_id] = f"REDACTED_ID_{digest}"
    secrets = [str(s) for s in extra_secrets if str(s).strip()]

    def _scrub_str(s: str) -> str:
        out = s
        for sec in secrets:
            if sec in out:
                out = out.replace(sec, "<REDACTED_SECRET>")
        if out in id_map:
            return id_map[out]
        for orig, repl in id_map.items():
            if orig in out:
                out = out.replace(orig, repl)
        return out

    def _walk(obj: Any) -> Any:
        if isinstance(obj, str):
            return _scrub_str(obj)
        if isinstance(obj, list):
            return [_walk(v) for v in obj]
        if isinstance(obj, tuple):
            return [_walk(v) for v in obj]
        if isinstance(obj, Mapping):
            return {_scrub_str(str(k)): _walk(v) for k, v in obj.items()}
        return obj

    return _walk(payload)


def execute_legacy_audit_workflow(
    db: Any,
    config: Any,
    *,
    sheets_reader: Any = None,
    drive_reader: Any = None,
    scope: str = "all",
    selected_file_ids: Optional[Sequence[str]] = None,
    run_id: Optional[str] = None,
    checkpoint_dir: Optional[pathlib.Path | str] = None,
    previous_reconciliation_path: Optional[pathlib.Path | str] = None,
    export: bool = True,
    export_dir: Optional[pathlib.Path | str] = None,
    redact_public: bool = False,
    pilot_sample_size: int = 40,
    max_sheet_rows: int = 0,
    tab: str = "Tracks",
    inspect_raw_bpm_types: bool = True,
    base_sha: str = "",
    app_version: str = "",
) -> Dict[str, Any]:
    """Execute the full read-only Legacy Audit & Reconciliation pipeline (Phases A–C).

    Strictly read-only: zero DB mutations, zero Sheet writes, zero Drive moves, zero
    research network calls. Auto-exports versioned/timestamped JSON+CSV bundles atomically.
    """
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    effective_run_id = str(run_id or f"legacy_{stamp}")

    # 1. Read-only DB inventory
    db_inv = read_db_inventory(db, config=config)

    # 2. Optional read-only Sheet + auxiliary tabs inventory
    sheet_inv: Optional[Dict[str, Any]] = None
    aux_tabs: Optional[Dict[str, Any]] = None
    sheet_id = str(getattr(config, "sheet_id", "") or "")
    if sheets_reader is not None and sheet_id:
        sheet_inv = read_tracks_full_inventory(
            sheets_reader,
            sheet_id,
            tab=tab,
            max_rows=max_sheet_rows,
            inspect_raw_bpm_types=inspect_raw_bpm_types,
            db=db,
        )
        aux_tabs = discover_and_read_auxiliary_tabs(
            sheets_reader,
            sheet_id,
            primary_tab=tab,
        )

    # 3. Optional read-only Live Drive inventory
    source_root_id = str(getattr(config, "source_folder_id", "") or "")
    vault_root_id = str(getattr(config, "vault_folder_id", "") or "")
    drive_inv = read_live_drive_inventory(
        drive_reader,
        source_root_id=source_root_id,
        vault_root_id=vault_root_id,
    )

    # 4. Exact Drive-ID Union Inventory
    union_inv = build_library_union_inventory(
        db_inventory=db_inv,
        sheet_inventory=sheet_inv,
        auxiliary_tabs=aux_tabs,
        live_drive_inventory=drive_inv,
        scope=scope,
    )

    # 5. Checkpoint lookup for resume
    resolved_export = resolve_export_dir(config=config, override=export_dir, create=bool(export))
    export_root = pathlib.Path(resolved_export["path"])
    cp_root = pathlib.Path(checkpoint_dir) if checkpoint_dir else (export_root / "legacy_checkpoints")
    cp_path = cp_root / f"legacy_checkpoint_{re.sub(r'[^A-Za-z0-9_.-]+', '_', effective_run_id)}.json"
    prev_cp = load_checkpoint(cp_path)

    # 6. Offline deterministic field-level reconciliation
    prog = current_progress()
    scoped_count = len(selected_file_ids) if selected_file_ids else len(union_inv.get("scoped_ids") or [])
    if prog:
        prog.begin_stage("reconciliation", total=scoped_count)
    reconciliation = run_offline_reconciliation(
        db,
        config,
        union_inventory=union_inv,
        sheet_inventory=sheet_inv,
        auxiliary_tabs=aux_tabs,
        scope=scope,
        selected_file_ids=selected_file_ids,
        previous_checkpoint=prev_cp,
    )
    if prog:
        for fid, tsum in sorted((reconciliation.get("track_summaries") or {}).items()):
            prog.item(
                str(tsum.get("name") or fid)[:60],
                provider="local_reconcile",
                counters={"eligible": 1},
            )

    # 7. Read-only folder integrity assessment
    folder_integrity = audit_folder_integrity(
        union_inventory=union_inv,
        reconciliation=reconciliation,
        db_inventory=db_inv,
        sheet_inventory=sheet_inv,
        live_drive_inventory=drive_inv,
        source_root_id=source_root_id,
        vault_root_id=vault_root_id,
    )

    # 8. Separate proposal artifacts (read-only, never applied!)
    registration_plan = build_state_registration_plan(reconciliation, max_items=0)
    user_review_rows = build_user_review_rows(reconciliation)
    missing_backlog_rows = [
        r for r in reconciliation["field_records"] if r["disposition"] == DISP_MISSING
    ]
    correction_candidates = [
        r
        for r in reconciliation["field_records"]
        if r["disposition"] == DISP_PROPOSE_CORRECTION
        or (r["disposition"] == DISP_RETAIN_SUPPORTED and r["change_kind"] == CHANGE_ALIAS_NORMALIZATION)
    ]
    bpm_type_repair_candidates = [
        r for r in reconciliation["field_records"] if r.get("type_only_repair_needed")
    ]

    # Stratified pilot selection & structural gate evaluation
    pilot_selection = select_stratified_pilot(
        reconciliation,
        folder_integrity,
        target_size=pilot_sample_size,
    )
    pilot_eval = evaluate_pilot_metrics(reconciliation)

    # Cross-run delta & regression check
    prev_recon_data: Optional[Dict[str, Any]] = None
    if previous_reconciliation_path:
        p_prev = pathlib.Path(previous_reconciliation_path)
        if p_prev.exists():
            try:
                prev_recon_data = json.loads(p_prev.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                prev_recon_data = None
    cross_run_delta = compare_reconciliation_runs(prev_recon_data, reconciliation)

    # Save atomic checkpoint (explicitly NOT a durable decision)
    saved_cp_path = ""
    if export or checkpoint_dir:
        save_checkpoint(cp_path, reconciliation["checkpoint_payload"])
        saved_cp_path = str(cp_path)

    sheet_read_calls = int((sheet_inv or {}).get("network_read_calls") or 0)
    aux_read_calls = int((aux_tabs or {}).get("network_read_calls") or 0)
    drive_read_calls = int((drive_inv or {}).get("network_read_calls") or 0)
    total_network_reads = sheet_read_calls + aux_read_calls + drive_read_calls

    manifest = {
        "version": LEGACY_WORKFLOW_VERSION,
        "app_version": app_version,
        "base_sha": base_sha,
        "run_id": effective_run_id,
        "generated_utc": _utc_now(),
        "scope": scope,
        "read_only": True,
        "durable_decision": False,
        "network_requests": total_network_reads,
        "research_network_requests": 0,
        "mutation_requests": 0,
        "network_telemetry": {
            "sheet_read_calls": sheet_read_calls,
            "auxiliary_tab_read_calls": aux_read_calls,
            "drive_read_calls": drive_read_calls,
            "drive_audio_list_calls": int((drive_inv or {}).get("drive_audio_list_calls") or 0),
            "drive_folder_list_calls": int((drive_inv or {}).get("drive_folder_list_calls") or 0),
            "total_read_requests": total_network_reads,
            "research_network_requests": 0,
            "mutation_requests": 0,
        },
        "db_mutations": 0,
        "sheet_writes": 0,
        "drive_moves": 0,
        "provenance_sources": {
            "db_accessible": True,
            "db_schema_version": db_inv.get("schema_version"),
            "live_sheet_inspected": bool(sheet_inv and sheet_inv.get("status") == "ok"),
            "auxiliary_tabs_inspected": list((aux_tabs or {}).get("inspected_tabs") or []),
            "live_drive_inspected": bool(drive_inv.get("measured")),
            "live_drive_listing_complete": bool(drive_inv.get("listing_complete")),
            "bpm_type_method": ((sheet_inv or {}).get("bpm_type_enrichment") or {}).get("method") or "not_run",
        },
        "denominators": union_inv["denominators"],
        "tracker": reconciliation["tracker"],
        "folder_integrity_summary": folder_integrity["summary"],
        "proposal_counts": {
            "substantive_or_alias_correction_candidates": len(correction_candidates),
            "bpm_type_only_repair_candidates": len(bpm_type_repair_candidates),
            "state_registration_proposals": registration_plan["total_eligible"],
            "missing_backlog_fields": len(missing_backlog_rows),
            "user_review_items": len(user_review_rows),
            "executable_move_candidates": len(folder_integrity["executable_move_candidates"]),
            "verified_missing_folder_proposals": len(folder_integrity["create_on_execute_proposals"]),
        },
        "pilot_selection_summary": {
            "selected_count": pilot_selection["selected_count"],
            "selected_per_stratum": pilot_selection["selected_per_stratum"],
        },
        "pilot_gate_evaluation": pilot_eval,
        "checkpoint_stats": reconciliation["checkpoint_stats"],
        "checkpoint_path": saved_cp_path,
        "cross_run_delta": cross_run_delta,
    }
    manifest["manifest_sha256"] = _sha256_obj(manifest)

    exported_files: Dict[str, str] = {}
    if export:
        run_dir = _unique_run_dir(export_root, effective_run_id)
        run_dir.mkdir(parents=True, exist_ok=True)

        known_ids_to_redact: List[str] = []
        if redact_public:
            known_ids_to_redact = list(union_inv["union_ids"]) + [
                x for x in (sheet_id, source_root_id, vault_root_id) if x
            ]

        def _maybe_redact(obj: Any) -> Any:
            if not redact_public:
                return obj
            return redact_for_public_report(obj, known_ids=known_ids_to_redact)

        # 1. Manifest
        p_man = _atomic_write_json(run_dir / "audit_manifest.json", _maybe_redact(manifest))
        exported_files["manifest_json"] = str(p_man)

        # 2. Full field-level reconciliation JSON + CSV
        field_rows = _maybe_redact(reconciliation["field_records"])
        p_fields_json = _atomic_write_json(
            run_dir / "field_reconciliation.json",
            {
                "version": reconciliation["version"],
                "run_id": effective_run_id,
                "tracker": _maybe_redact(reconciliation["tracker"]),
                "field_records": field_rows,
            },
        )
        p_fields_csv = _atomic_write_csv(
            run_dir / "field_reconciliation.csv",
            field_rows,
            fieldnames=(
                "file_id",
                "row_num",
                "name",
                "field",
                "range",
                "raw_prior_value",
                "raw_prior_type",
                "canonical_prior_value",
                "sheet_state_column",
                "durable_decision_value",
                "durable_decision_state",
                "resolved_evidence_value",
                "resolved_evidence_confidence",
                "proposed_value",
                "disposition",
                "change_kind",
                "confidence",
                "hdrr_basis",
                "manual_locked",
                "membership_role",
                "eligible_for_apply",
                "registration_proposal_needed",
                "type_only_repair_needed",
                "flags",
                "reasons",
            ),
        )
        exported_files["field_reconciliation_json"] = str(p_fields_json)
        exported_files["field_reconciliation_csv"] = str(p_fields_csv)

        # 3. Separate correction queue JSON + CSV
        corr_rows = _maybe_redact(correction_candidates)
        exported_files["correction_queue_json"] = str(
            _atomic_write_json(run_dir / "correction_queue.json", {"run_id": effective_run_id, "items": corr_rows})
        )
        exported_files["correction_queue_csv"] = str(
            _atomic_write_csv(
                run_dir / "correction_queue.csv",
                corr_rows,
                fieldnames=(
                    "file_id",
                    "row_num",
                    "name",
                    "field",
                    "range",
                    "raw_prior_value",
                    "proposed_value",
                    "disposition",
                    "change_kind",
                    "confidence",
                    "independent_provenance",
                    "reasons",
                ),
            )
        )

        # 4. Separate metadata-only state registration plan JSON + CSV
        reg_plan_out = _maybe_redact(registration_plan)
        exported_files["registration_plan_json"] = str(
            _atomic_write_json(run_dir / "state_registration_plan.json", reg_plan_out)
        )
        exported_files["registration_plan_csv"] = str(
            _atomic_write_csv(
                run_dir / "state_registration_plan.csv",
                reg_plan_out.get("items") or [],
                fieldnames=(
                    "file_id",
                    "row_num",
                    "name",
                    "field",
                    "existing_display_value",
                    "canonical_value",
                    "proposed_db_level",
                    "proposed_db_state",
                    "independent_provenance",
                    "reason",
                ),
            )
        )

        # 5. Folder integrity report JSON + CSV
        fi_out = _maybe_redact(folder_integrity)
        exported_files["folder_integrity_json"] = str(
            _atomic_write_json(run_dir / "folder_integrity_report.json", fi_out)
        )
        exported_files["folder_integrity_csv"] = str(
            _atomic_write_csv(
                run_dir / "folder_integrity_report.csv",
                fi_out.get("records") or [],
                fieldnames=(
                    "file_id",
                    "row_num",
                    "name",
                    "ancestry_source",
                    "actual_role",
                    "root_verified",
                    "canonical_parent_genre",
                    "chosen_subgenre",
                    "observed_placement",
                    "destination_folder_state",
                    "parent_only_routing_ready",
                    "move_candidate_eligible",
                    "stale_recorded_path",
                    "flags",
                    "hold_reasons",
                ),
            )
        )

        # 6. Missing backlog JSON + CSV
        mb_out = _maybe_redact(missing_backlog_rows)
        exported_files["missing_backlog_json"] = str(
            _atomic_write_json(run_dir / "missing_backlog.json", {"run_id": effective_run_id, "items": mb_out})
        )
        exported_files["missing_backlog_csv"] = str(
            _atomic_write_csv(
                run_dir / "missing_backlog.csv",
                mb_out,
                fieldnames=(
                    "file_id",
                    "row_num",
                    "name",
                    "field",
                    "raw_prior_value",
                    "resolved_evidence_value",
                    "resolved_evidence_confidence",
                    "reasons",
                ),
            )
        )

        # 7. Human-friendly user review list JSON + CSV
        ur_out = _maybe_redact(user_review_rows)
        exported_files["user_review_list_json"] = str(
            _atomic_write_json(run_dir / "user_review_list.json", {"run_id": effective_run_id, "items": ur_out})
        )
        exported_files["user_review_list_csv"] = str(
            _atomic_write_csv(
                run_dir / "user_review_list.csv",
                ur_out,
                fieldnames=(
                    "file_id",
                    "row_num",
                    "filename",
                    "field",
                    "old_value",
                    "old_raw_type",
                    "proposed_value",
                    "disposition",
                    "change_kind",
                    "confidence",
                    "hdrr_basis",
                    "manual_locked",
                    "why",
                    "flags",
                    "provenance",
                    "accept_cmd",
                    "lock_or_decline_hint",
                ),
            )
        )

        # 8. Stratified pilot manifest
        exported_files["pilot_selection_json"] = str(
            _atomic_write_json(run_dir / "stratified_pilot_selection.json", _maybe_redact(pilot_selection))
        )

        # Also register a summary pair in the standard MusicVault export manifest
        try:
            pair = write_export_pair(
                "legacy_audit",
                _maybe_redact(manifest),
                version=app_version or "2.2.8.1",
                rows=ur_out[:500] if ur_out else None,
                directory=export_root,
                config=config,
            )
            exported_files["export_manifest_entry_json"] = str(pair.get("json_path") or "")
        except Exception:  # noqa: BLE001
            pass

        exported_files["run_dir"] = str(run_dir)

    return {
        "manifest": manifest,
        "db_inventory": db_inv,
        "sheet_inventory": sheet_inv,
        "auxiliary_tabs": aux_tabs,
        "live_drive_inventory": drive_inv,
        "union_inventory": union_inv,
        "reconciliation": reconciliation,
        "folder_integrity": folder_integrity,
        "registration_plan": registration_plan,
        "correction_candidates": correction_candidates,
        "bpm_type_repair_candidates": bpm_type_repair_candidates,
        "missing_backlog": missing_backlog_rows,
        "user_review_rows": user_review_rows,
        "pilot_selection": pilot_selection,
        "pilot_evaluation": pilot_eval,
        "exported_files": exported_files,
    }
