"""One read-only owner reconciliation flow and automatic exports (v2.2.10 Phase 02).

This module composes the existing engines into a single, bounded owner operation:

* acoustic-retirement authority audit (historical rows marked retired, never deleted);
* exact-ID inventory union across local DB, live Sheet snapshot (when supplied) and Drive
  snapshot (when supplied), with completeness evidence;
* 70-style missing Sheet-row registration preview, strictly separated from metadata eligibility;
* re-evaluation of old state registrations / BPM proposals by non-acoustic authority;
* safe DB-only refresh proposals for stale cached path/status (never a move);
* Vault classification summary (verified / historical agreement unverified / review groups);
* changes since the previous owner export run;
* separate approval surfaces (nothing is approved or executed here);
* automatic JSON + CSV + summary export directly to owner Download, atomic and verified.

Default mode is strictly read-only: zero Sheet writes, zero Drive moves, zero folder creation,
zero registration, zero DB mutation and zero provider/AI/paid queries.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from .acoustic_retirement import (
    ACOUSTIC_RETIREMENT_VERSION,
    audit_retired_acoustic_authority,
    classify_durable_decision,
    is_acoustic_evidence_token,
)
from .authority_contract import AUTHORITY_CONTRACT_VERSION, canonical_field_decision
from .exports import (
    OWNER_MANIFEST_NAME,
    OWNER_EXPORT_VERSION,
    write_owner_export_bundle,
)
from .vault_placement import VAULT_PLACEMENT_VERSION, build_vault_integrity_report

OWNER_RECONCILE_VERSION = "v2.2.10_owner_reconcile"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _db_track_rows(db: Any) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    try:
        tracks = db.get_all_tracks(live_only=False)
    except Exception:
        tracks = []
    for track in tracks or []:
        fid = _text(getattr(track, "file_id", ""))
        if not fid:
            continue
        meta = getattr(track, "metadata", None)
        rows.append(
            {
                "file_id": fid,
                "name": _text(getattr(track, "name", "")),
                "parent_id": _text(getattr(track, "parent_id", "")),
                "source_folder": _text(getattr(track, "source_folder", "")),
                "cached_path": _text(getattr(track, "path", "") or getattr(track, "drive_path", "")),
                "content_version": _text(getattr(meta, "version", "") or getattr(track, "content_version", "")),
            }
        )
    return sorted(rows, key=lambda r: r["file_id"])


def _sheet_rows_by_id(sheet_inventory: Optional[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    if not sheet_inventory:
        return {}
    rows = sheet_inventory.get("rows_by_id")
    if isinstance(rows, Mapping):
        return {str(k): dict(v or {}) for k, v in rows.items()}
    rows = sheet_inventory.get("rows") or sheet_inventory.get("records") or []
    out: Dict[str, Dict[str, Any]] = {}
    for row in rows or []:
        if not isinstance(row, Mapping):
            continue
        fid = _text(row.get("file_id") or row.get("File ID") or row.get("id"))
        if fid:
            out[fid] = dict(row)
    return out


def _drive_files_by_id(drive_inventory: Optional[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    if not drive_inventory:
        return {}
    files = drive_inventory.get("files_by_id")
    if isinstance(files, Mapping):
        return {str(k): dict(v or {}) for k, v in files.items()}
    files = drive_inventory.get("files") or []
    out: Dict[str, Dict[str, Any]] = {}
    for item in files or []:
        if not isinstance(item, Mapping):
            continue
        fid = _text(item.get("file_id") or item.get("id"))
        if fid:
            out[fid] = dict(item)
    return out


def build_exact_id_inventory(
    db_rows: Sequence[Mapping[str, Any]],
    *,
    sheet_rows_by_id: Optional[Mapping[str, Mapping[str, Any]]] = None,
    drive_files_by_id: Optional[Mapping[str, Mapping[str, Any]]] = None,
    sheet_complete: bool = False,
    drive_complete: bool = False,
    sheet_duplicate_ids: Optional[Mapping[str, Any]] = None,
    vault_root_id: str = "",
    source_root_id: str = "",
) -> Dict[str, Any]:
    """Exact-ID union across DB, live Sheet snapshot and both Drive roots, with completeness."""
    db_by_id = {str(r["file_id"]): dict(r) for r in db_rows if _text(r.get("file_id"))}
    sheet_map = {str(k): dict(v or {}) for k, v in (sheet_rows_by_id or {}).items() if _text(k)}
    drive_map = {str(k): dict(v or {}) for k, v in (drive_files_by_id or {}).items() if _text(k)}
    union_ids = sorted(set(db_by_id) | set(sheet_map) | set(drive_map))

    duplicates: List[Dict[str, Any]] = []
    for fid, info in sorted((sheet_duplicate_ids or {}).items()):
        duplicates.append({"file_id": str(fid), "source": "sheet", "detail": info})
    # Exact-ID lists cannot contain duplicates; duplicate *sheets* rows are passed in explicitly.

    orphans_sheet = sorted(set(sheet_map) - set(db_by_id))
    orphans_drive = sorted(set(drive_map) - set(db_by_id))
    missing_sheet_rows = sorted(set(db_by_id) - set(sheet_map)) if sheet_map else []
    # Registration preview is independent from metadata research eligibility.
    registration_preview: List[Dict[str, Any]] = []
    if sheet_map:
        for fid in missing_sheet_rows:
            row = db_by_id[fid]
            registration_preview.append(
                {
                    "file_id": fid,
                    "name": row.get("name") or "",
                    "sheet_row_registration": "preview_only",
                    "metadata_eligibility": "separate_not_blocking_registration",
                    "metadata_status": "requires_nonacoustic_authority_review",
                    "research_required_to_register": False,
                    "approved": False,
                    "executed": False,
                }
            )

    stale_flags: List[Dict[str, Any]] = []
    safe_refresh_candidates: List[str] = []
    for fid in sorted(set(db_by_id) & set(sheet_map)):
        srow = sheet_map[fid]
        sfields = srow.get("fields") or srow.get("cells") or {}
        status = _text((sfields.get("status") or {}).get("value") if isinstance(sfields.get("status"), Mapping) else sfields.get("status")).upper()
        src_folder = _text((sfields.get("source_folder") or {}).get("value") if isinstance(sfields.get("source_folder"), Mapping) else sfields.get("source_folder"))
        role = ""
        file_info = drive_map.get(fid) or {}
        if file_info:
            role = _text(file_info.get("role")).lower()
            ancestry_ids = [str(a) for a in (file_info.get("ancestry_ids") or [])]
        else:
            ancestry_ids = []
            if vault_root_id and _text(db_by_id[fid].get("parent_id")) == _text(vault_root_id):
                role = "vault"
        cached_stale = bool(
            (status == "MOVED" and role in ("vault", "source"))
            or (role == "vault" and src_folder and "unsorted" in src_folder.lower())
        )
        if cached_stale:
            verified = False
            if drive_map and vault_root_id:
                verified = bool(ancestry_ids and ancestry_ids[0] == str(vault_root_id) and role == "vault")
            stale_flags.append(
                {
                    "file_id": fid,
                    "cached_status": status,
                    "cached_source_folder": src_folder,
                    "observed_role": role or "unknown",
                    "live_ancestry_verified": verified,
                    "actual_wrong_placement": False,
                    "classification": "stale_cached_path_or_status",
                    "refresh_surface": "db_only_refresh_after_verified_ancestry",
                    "proposed_refresh_only": True,
                    "safe_db_only_refresh_candidate": bool(verified),
                    "executed": False,
                }
            )
            if verified:
                safe_refresh_candidates.append(fid)

    per_source = {
        "database": {
            "count": len(db_by_id),
            "file_ids": sorted(db_by_id),
            "complete": True,
            "completeness": "local_sqlite_tracks_exact_id_read_only",
        },
        "sheet": {
            "count": len(sheet_map),
            "complete": bool(sheet_complete),
            "completeness": "live_sheet_read_complete" if sheet_complete else (
                "not_connected_or_not_supplied" if not sheet_map else "partial_snapshot"
            ),
            "file_ids": sorted(sheet_map),
        },
        "drive": {
            "count": len(drive_map),
            "complete": bool(drive_complete),
            "completeness": "live_drive_read_complete" if drive_complete else (
                "not_connected_or_not_supplied" if not drive_map else "partial_snapshot"
            ),
            "file_ids": sorted(drive_map),
            "configured_source_root_id": _text(source_root_id),
            "configured_vault_root_id": _text(vault_root_id),
        },
    }
    return {
        "version": OWNER_RECONCILE_VERSION,
        "exact_id_union_count": len(union_ids),
        "distinct_db_tracks": len(db_by_id),
        "distinct_sheet_tracks": len(sheet_map),
        "distinct_drive_tracks": len(drive_map),
        "both_sources_count": len(set(db_by_id) & set(drive_map)),
        "per_source": per_source,
        "duplicates": duplicates,
        "orphans_in_sheet_not_db": orphans_sheet,
        "orphans_in_drive_not_db": orphans_drive,
        "missing_sheet_row_registrations": {
            "count": len(missing_sheet_rows),
            "file_ids": missing_sheet_rows,
            "preview": registration_preview,
            "separate_from_metadata_eligibility": True,
            "approved": False,
            "executed": False,
            "note": "Registration preview is never blocked by missing research and never removes tracks.",
        },
        "stale_cached_path_or_status": {
            "count": len(stale_flags),
            "records": stale_flags,
            "safe_db_only_refresh_candidates": safe_refresh_candidates,
            "actual_wrong_placement_inferred": False,
            "moves_authorized": False,
            "note": "Stale cached path/status is not proof of wrong placement; refresh is DB-only after verified live ancestry.",
        },
        "union_file_ids": union_ids,
        "never_remove_missing_from_one_input": True,
    }


def _historical_authority_audit(db: Any, *, file_ids: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """Re-evaluate stored durable decisions by non-acoustic authority and list exclusions."""
    try:
        conn_ctx = db._get_connection()
        with conn_ctx as conn:
            has = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='field_decisions'"
            ).fetchone()
            rows: List[Dict[str, Any]] = []
            if has:
                q = "SELECT file_id, field_name, value, level, state, reason FROM field_decisions"
                params: Sequence[Any] = ()
                if file_ids:
                    placeholders = ",".join("?" for _ in file_ids)
                    q += f" WHERE file_id IN ({placeholders})"
                    params = list(file_ids)
                rows = [dict(r) for r in conn.execute(q, params).fetchall()]
    except Exception as exc:
        return {
            "status": "authority_read_failed_fail_closed",
            "error": db_redact(getattr(db, "config", None), str(exc)),
            "rows_considered": 0,
            "excluded": [],
            "counts": {},
        }

    counts: Counter = Counter()
    excluded: List[Dict[str, Any]] = []
    bpm_proposals: List[Dict[str, Any]] = []
    for row in rows:
        field = _text(row.get("field_name")).lower()
        state = _text(row.get("state"))
        info = classify_durable_decision(row)
        if field == "bpm":
            bpm_proposals.append(
                {
                    "file_id": row.get("file_id"),
                    "field": field,
                    "value": row.get("value"),
                    "state": state,
                    "provenance_status": info.get("status"),
                    "eligible_after_audit": bool(not info.get("hold") and state.upper() not in ("ACOUSTIC_ONLY",)),
                }
            )
        if info.get("hold") and state.upper() not in ("USER_LOCKED", "MANUAL_OVERRIDE", "VERIFIED", "MANUAL"):
            counts["excluded_retired_or_unknown"] += 1
            counts[f"excluded:{info.get('status')}"] += 1
            counts[f"field:{field}"] += 1
            excluded.append(
                {
                    "file_id": row.get("file_id"),
                    "field": field,
                    "value": row.get("value"),
                    "state": state,
                    "classification": info.get("status"),
                    "reason_code": info.get("code"),
                    "proposed_action": "hold_for_review_replacement",
                    "delete": False,
                    "executed": False,
                }
            )
        elif state.upper() in ("USER_LOCKED", "MANUAL_OVERRIDE", "VERIFIED", "MANUAL"):
            counts["manual_owner_preserved"] += 1
        else:
            counts["eligible_independent"] += 1
    return {
        "status": "re_evaluated_offline_nonacoustic",
        "version": ACOUSTIC_RETIREMENT_VERSION,
        "rows_considered": len(rows),
        "counts": dict(sorted(counts.items())),
        "manual_preserved": int(counts["manual_owner_preserved"]),
        "eligible_independent": int(counts["eligible_independent"]),
        "excluded": excluded,
        "bpm_proposals_count": len(bpm_proposals),
        "bpm_proposals": bpm_proposals,
        "note": (
            "Stored decisions with acoustic or unknown provenance are excluded from trusted authority; "
            "they are never deleted or converted into durable trusted decisions."
        ),
    }


def db_redact(config: Any, text: str) -> str:
    redactor = getattr(config, "redact", None)
    if callable(redactor):
        try:
            return redactor(text)
        except Exception:
            return text
    return text


def _prior_run_comparison(export_dir: Any, operation: str = "owner_reconcile") -> Dict[str, Any]:
    import json

    folder = Path(export_dir)
    manifest = folder / OWNER_MANIFEST_NAME
    if not manifest.exists():
        return {"status": "no_prior_owner_run", "prior_run_id": "", "changed_since_prior": {}}
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        entries = [e for e in (data.get("exports") or []) if e.get("operation") == operation]
    except Exception as exc:
        return {"status": "prior_manifest_unreadable", "error": str(exc), "changed_since_prior": {}}
    if len(entries) < 2:
        return {
            "status": "no_prior_owner_run" if not entries else "baseline_run_recorded",
            "prior_run_id": entries[-1].get("run_id") if entries else "",
            "changed_since_prior": {},
        }
    prior = entries[-2]
    prior_json = Path(prior.get("json_path") or "")
    if not prior_json.is_file():
        return {
            "status": "prior_export_file_missing",
            "prior_run_id": prior.get("run_id"),
            "changed_since_prior": {},
        }
    try:
        prior_payload = json.loads(prior_json.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"status": "prior_export_unreadable", "error": str(exc), "prior_run_id": prior.get("run_id")}
    return {
        "status": "compared",
        "prior_run_id": prior.get("run_id"),
        "prior_json_path": str(prior_json),
        "prior_union_file_ids_count": prior_payload.get("inventory", {}).get("exact_id_union_count"),
        "prior_acoustic_summary": (prior_payload.get("acoustic_retirement") or {}).get("summary"),
        "prior_inventory_missing_rows": (prior_payload.get("inventory") or {}).get("missing_sheet_row_registrations", {}).get("count"),
        "changed_since_prior": {
            "note": "Compare counts above with current run outputs; exact per-ID diff is in prior JSON.",
        },
    }


def build_owner_reconciliation(
    config: Any,
    db: Any,
    *,
    sheet_inventory: Optional[Mapping[str, Any]] = None,
    drive_inventory: Optional[Mapping[str, Any]] = None,
    file_ids: Optional[Sequence[str]] = None,
    vault_records: Optional[Sequence[Mapping[str, Any]]] = None,
    sheet_complete: bool = False,
    drive_complete: bool = False,
    previous_payload: Optional[Mapping[str, Any]] = None,
    errors: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Compose the read-only owner reconciliation preview. No writes or network calls."""
    db_rows = _db_track_rows(db)
    wanted = {str(f).strip() for f in (file_ids or []) if str(f).strip()}
    if wanted:
        db_rows = [r for r in db_rows if r["file_id"] in wanted]
    sheet_map = _sheet_rows_by_id(sheet_inventory)
    if wanted and sheet_map:
        sheet_map = {k: v for k, v in sheet_map.items() if k in wanted}
    drive_map = _drive_files_by_id(drive_inventory)
    if wanted and drive_map:
        drive_map = {k: v for k, v in drive_map.items() if k in wanted}
    sheet_rows_by_id = {
        fid: dict(row.get("fields") or row.get("cells") or {})
        for fid, row in sheet_map.items()
        if isinstance(row, Mapping)
    }
    acoustic_audit = audit_retired_acoustic_authority(
        db,
        file_ids=sorted(wanted) if wanted else None,
        sheet_rows_by_id=sheet_rows_by_id or None,
    )
    inventory = build_exact_id_inventory(
        db_rows,
        sheet_rows_by_id=sheet_map,
        drive_files_by_id=drive_map,
        sheet_complete=sheet_complete,
        drive_complete=drive_complete,
        sheet_duplicate_ids=(sheet_inventory or {}).get("duplicate_ids") if sheet_inventory else None,
        vault_root_id=_text(getattr(config, "vault_folder_id", "") or (config.get("VAULT_FOLDER_ID", "") if callable(getattr(config, "get", None)) else "")),
        source_root_id=_text(getattr(config, "source_folder_id", "") or (config.get("SOURCE_FOLDER_ID", "") if callable(getattr(config, "get", None)) else "")),
    )
    historical = _historical_authority_audit(db, file_ids=sorted(wanted) if wanted else None)

    vault_report: Dict[str, Any]
    if vault_records is not None:
        vault_report = build_vault_integrity_report(vault_records)
        vault_report["status"] = "evaluated_from_supplied_records"
    else:
        vault_report = {
            "version": VAULT_PLACEMENT_VERSION,
            "status": "not_run_live_drive_or_records_unavailable",
            "read_only": True,
            "folder_moves_executed": 0,
            "folders_created": 0,
            "total": 0,
            "classification_counts": {},
            "readiness_counts": {},
            "actionable_groups": {},
            "review_cases": [],
            "records": [],
            "note": (
                "Vault classification requires verified live Drive ancestry plus canonical authority; "
                "it is not inferred from folder names or cached Sheet status."
            ),
        }

    actionable_rows: List[Dict[str, Any]] = []
    for item in acoustic_audit.get("durable_retired_acoustic") or []:
        actionable_rows.append(
            {
                "group": "retired_acoustic_durable_decision",
                "file_id": item.get("file_id"),
                "field": item.get("field_name"),
                "detail": f"{item.get('value')} ({item.get('state')})",
                "action": "hold_for_review_replacement",
                "executed": False,
            }
        )
    for item in acoustic_audit.get("durable_mixed_requires_recompute") or []:
        actionable_rows.append(
            {
                "group": "mixed_provenance_requires_recompute",
                "file_id": item.get("file_id"),
                "field": item.get("field_name"),
                "detail": f"{item.get('value')} ({item.get('state')})",
                "action": "recompute_without_acoustic_then_review",
                "executed": False,
            }
        )
    for item in inventory["missing_sheet_row_registrations"]["preview"]:
        actionable_rows.append(
            {
                "group": "missing_sheet_row_registration_preview",
                "file_id": item["file_id"],
                "field": "sheet_row",
                "detail": item.get("name") or "",
                "action": "preview_registration_separate_from_metadata",
                "executed": False,
            }
        )
    for item in inventory["stale_cached_path_or_status"]["records"]:
        actionable_rows.append(
            {
                "group": "stale_cached_path_or_status",
                "file_id": item["file_id"],
                "field": "placement_cache",
                "detail": f"{item.get('cached_status')} / {item.get('cached_source_folder')}",
                "action": item.get("refresh_surface"),
                "executed": False,
            }
        )
    if vault_report.get("review_cases"):
        for item in vault_report["review_cases"]:
            actionable_rows.append(
                {
                    "group": "vault_review",
                    "file_id": item.get("file_id"),
                    "field": "placement",
                    "detail": f"{item.get('classification')}: {'; '.join(item.get('reasons') or [])}",
                    "action": "owner_review_with_controls",
                    "executed": False,
                }
            )

    if previous_payload is None:
        comparison = {"status": "not_compared_no_prior_payload", "changed_since_prior": {}}
    else:
        prev_inv = previous_payload.get("inventory") or {}
        prev_ids = set(prev_inv.get("union_file_ids") or [])
        cur_ids = set(inventory.get("union_file_ids") or [])
        comparison = {
            "status": "compared",
            "added_ids": sorted(cur_ids - prev_ids),
            "removed_ids": sorted(prev_ids - cur_ids),
            "union_count_delta": len(cur_ids) - len(prev_ids),
            "prior_acoustic_summary": (previous_payload.get("acoustic_retirement") or {}).get("summary"),
            "prior_missing_sheet_rows": (prev_inv.get("missing_sheet_row_registrations") or {}).get("count"),
        }

    errors_list = [db_redact(config, str(e)) for e in (errors or []) if str(e).strip()]
    payload = {
        "version": OWNER_RECONCILE_VERSION,
        "engine_versions": {
            "acoustic_retirement": ACOUSTIC_RETIREMENT_VERSION,
            "authority_contract": AUTHORITY_CONTRACT_VERSION,
            "vault_placement": VAULT_PLACEMENT_VERSION,
            "owner_exports": OWNER_EXPORT_VERSION,
        },
        "operation": "owner_reconcile",
        "generated_utc": _utc_now(),
        "mode": "read_only_preview",
        "read_only": True,
        "status": "completed_read_only_with_errors" if errors_list else "completed_read_only",
        "live_completeness": {
            "database": "complete_local_read_only",
            "sheet": "complete" if sheet_complete else ("partial_snapshot" if sheet_map else "not_connected_or_not_supplied"),
            "drive": "complete" if drive_complete else ("partial_snapshot" if drive_map else "not_connected_or_not_supplied"),
        },
        "errors": errors_list,
        "counts": {
            "exact_id_union": inventory["exact_id_union_count"],
            "database_tracks": inventory["distinct_db_tracks"],
            "sheet_tracks": inventory["distinct_sheet_tracks"],
            "drive_tracks": inventory["distinct_drive_tracks"],
            "missing_sheet_row_registrations": inventory["missing_sheet_row_registrations"]["count"],
            "stale_cached_flags": inventory["stale_cached_path_or_status"]["count"],
            "durable_decisions_excluded": historical["counts"].get("excluded_retired_or_unknown", 0),
            "manual_owner_preserved": acoustic_audit["summary"].get("durable_manual_preserved", 0),
            "durable_independent_preserved": acoustic_audit["summary"].get("durable_independent_preserved", 0),
            "vault_review_cases": len(vault_report.get("review_cases") or []),
            "actionable_rows": len(actionable_rows),
        },
        "acoustic_retirement": acoustic_audit,
        "historical_authority_re_evaluation": historical,
        "inventory": inventory,
        "vault_integrity": vault_report,
        "changes_since_prior_run": comparison,
        "actionable_groups": {
            "holds_retired_evidence": [r for r in actionable_rows if r["group"].startswith("retired_acoustic")],
            "mixed_evidence_recompute": [r for r in actionable_rows if r["group"].startswith("mixed")],
            "missing_sheet_rows_registration_preview": inventory["missing_sheet_row_registrations"]["preview"],
            "stale_cached_state_refresh_preview": inventory["stale_cached_path_or_status"]["records"],
            "vault_review": vault_report.get("review_cases") or [],
        },
        "approval_surfaces": [
            {
                "surface": "metadata_sheet_writes",
                "status": "requires_separate_explicit_approval",
                "approved": False,
                "executed": False,
                "this_run_may_approve": False,
            },
            {
                "surface": "sheet_row_registration",
                "status": "preview_only_requires_separate_explicit_approval",
                "approved": False,
                "executed": False,
                "this_run_may_approve": False,
            },
            {
                "surface": "vault_parent_moves",
                "status": "requires_separate_explicit_approval_and_fresh_preflight",
                "approved": False,
                "executed": False,
                "this_run_may_approve": False,
            },
            {
                "surface": "missing_folder_creation",
                "status": "proposal_only_requires_separate_explicit_approval",
                "approved": False,
                "executed": False,
                "this_run_may_approve": False,
            },
            {
                "surface": "db_only_stale_state_refresh",
                "status": "proposal_only_requires_separate_explicit_approval",
                "approved": False,
                "executed": False,
                "this_run_may_approve": False,
            },
        ],
        "no_mutation_counters": {
            "sheet_writes": 0,
            "sheet_cell_erases": 0,
            "drive_moves": 0,
            "folders_created": 0,
            "db_mutations": 0,
            "registrations_executed": 0,
            "durable_decisions_created": 0,
            "acoustic_jobs_created": 0,
            "acoustic_audio_bytes_read": 0,
            "network_requests": 0,
            "provider_calls": 0,
            "ai_calls": 0,
            "paid_queries": 0,
            "production_mutations": 0,
        },
        "owner_acceptance": {
            "single_read_only_flow": "musicvault owner-reconcile --export-dir <writable Download folder>",
            "default_export_location": "/sdcard/Download (direct; no nested-only path, no private-storage fallback)",
            "review_required": True,
            "production_status": "HOLD",
        },
    }
    return payload


def run_owner_reconcile(
    config: Any,
    db: Any,
    *,
    export_dir: Optional[Any] = None,
    sheet_inventory: Optional[Mapping[str, Any]] = None,
    drive_inventory: Optional[Mapping[str, Any]] = None,
    file_ids: Optional[Sequence[str]] = None,
    vault_records: Optional[Sequence[Mapping[str, Any]]] = None,
    sheet_complete: bool = False,
    drive_complete: bool = False,
    errors: Optional[Sequence[str]] = None,
    write_exports: bool = True,
) -> Dict[str, Any]:
    """Run the read-only owner reconciliation and export JSON/CSV/summary automatically."""
    payload = build_owner_reconciliation(
        config,
        db,
        sheet_inventory=sheet_inventory,
        drive_inventory=drive_inventory,
        file_ids=file_ids,
        vault_records=vault_records,
        sheet_complete=sheet_complete,
        drive_complete=drive_complete,
        errors=errors,
    )
    if write_exports:
        # Automatic exports go to resolved owner directory (fail loudly if inaccessible).
        prior = _prior_run_comparison(export_dir or _resolved_dir(config, export_dir))
        payload["changes_since_prior_run"] = prior
        rows: List[Dict[str, Any]] = []
        for group, items in (payload.get("actionable_groups") or {}).items():
            for item in items or []:
                if not isinstance(item, Mapping):
                    continue
                rows.append(
                    {
                        "group": group,
                        "file_id": item.get("file_id"),
                        "field": item.get("field") or "sheet_row",
                        "classification": item.get("classification") or "",
                        "detail": item.get("detail") or item.get("name") or "",
                        "action": item.get("action") or item.get("suggested_action") or "",
                        "executed": False,
                    }
                )
        summary = _summary_text(payload)
        export = write_owner_export_bundle(
            "owner_reconcile",
            payload,
            rows=rows,
            summary=summary,
            version="2.2.10",
            config=config,
            directory=export_dir,
        )
        payload["export"] = export
    return payload


def _resolved_dir(config: Any, override: Any) -> str:
    from .exports import resolve_owner_export_dir

    return str(resolve_owner_export_dir(config, override)["path"])


def _summary_text(payload: Mapping[str, Any]) -> str:
    counts = payload.get("counts") or {}
    inv = payload.get("inventory") or {}
    lines = [
        "MusicVault v2.2.10 owner reconciliation (READ-ONLY PREVIEW)",
        f"Generated UTC: {payload.get('generated_utc')}",
        f"Status: {payload.get('status')}",
        f"Exact-ID union: {counts.get('exact_id_union', 0)} "
        f"(DB {counts.get('database_tracks', 0)}, Sheet {counts.get('sheet_tracks', 0)}, Drive {counts.get('drive_tracks', 0)})",
        f"Missing Sheet-row registrations preview: {counts.get('missing_sheet_row_registrations', 0)} "
        "(registration preview separate from metadata eligibility; not executed)",
        f"Stale cached path/status flags: {counts.get('stale_cached_flags', 0)} (DB-only refresh candidates: "
        f"{len(inv.get('stale_cached_path_or_status', {}).get('safe_db_only_refresh_candidates') or [])}; no moves)",
        f"Durable decisions excluded (retired/unknown): {counts.get('durable_decisions_excluded', 0)}",
        f"Manual owner decisions preserved: {counts.get('manual_owner_preserved', 0)}",
        f"Independently supported decisions preserved: {counts.get('durable_independent_preserved', 0)}",
        f"Vault review cases: {counts.get('vault_review_cases', 0)}",
        "",
        "Approval surfaces (all separate, none approved or executed this run):",
    ]
    for surface in payload.get("approval_surfaces") or []:
        lines.append(f"  - {surface.get('surface')}: {surface.get('status')}")
    lines += [
        "",
        "No Sheet writes, no Drive moves, no folder creation, no DB mutation, no provider/AI/paid calls,",
        "and no acoustic analysis. Acoustic evidence is retired and held/audited as history only.",
        "Production status: HOLD.",
        "",
    ]
    return "\n".join(lines)


def summarize_retired_acoustic_cli(db: Any, config: Any, write_exports: bool = False) -> Dict[str, Any]:
    """Small read-only acoustic retirement report used by the replacement CLI command."""
    audit = audit_retired_acoustic_authority(db)
    return {
        "version": "v2.2.10_acoustic_retired_audit",
        "read_only": True,
        "writes": 0,
        "acoustic_retired": True,
        "audit": audit,
    }
