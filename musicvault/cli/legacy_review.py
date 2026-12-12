"""Coherent CLI handlers for Legacy Metadata Reconciliation & Library Integrity.

Exposes three read-only-first operator commands:
- ``run_legacy_audit`` (``musicvault legacy-audit``)
- ``run_legacy_review`` (``musicvault legacy-review``)
- ``run_legacy_reconcile_preview`` (``musicvault legacy-reconcile-preview``)

Default mode is 100% read-only and offline (zero network calls, zero DB writes,
zero Sheet writes, zero Drive moves). Live Sheet/Drive reads are strictly read-only
and opt-in via ``--live-sheet`` / ``--live-drive``.
"""
from __future__ import annotations

import json
import pathlib
import subprocess
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import __version__
from ..core.bpm_type_audit import audit_bpm_cell_types, build_bpm_type_repair_queue
from ..core.exports import resolve_export_dir
from ..core.legacy_reconciliation import CORE_FIELDS
from ..core.legacy_workflow import (
    build_legacy_correction_sheet_queue,
    build_state_registration_plan,
    execute_legacy_audit_workflow,
)
from ..core.live_progress import current as current_progress, progress_operation
from .v225 import _write_json_file


def _git_head_sha() -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=3,
        ).strip()
        return out
    except Exception:  # noqa: BLE001
        return ""


def _load_ids_file(path: Optional[pathlib.Path | str]) -> List[str]:
    if not path:
        return []
    p = pathlib.Path(path)
    if not p.exists():
        raise FileNotFoundError(f"IDs file not found: {p}")
    out: List[str] = []
    for line in p.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            out.append(s)
    return out


def _resolve_read_only_sheets(config: Any) -> Any:
    from .commands import _resolve_sheets_service

    return _resolve_sheets_service(config)


def _resolve_read_only_drive(config: Any) -> Any:
    from .commands import _resolve_drive_service

    return _resolve_drive_service(config)


def _discover_latest_audit_dir(export_root: pathlib.Path) -> Optional[pathlib.Path]:
    if not export_root.exists():
        return None
    candidates: List[Tuple[str, pathlib.Path]] = []
    for child in export_root.iterdir():
        if not child.is_dir() or not child.name.startswith("legacy_reconciliation_"):
            continue
        man = child / "audit_manifest.json"
        if not man.exists():
            continue
        try:
            data = json.loads(man.read_text(encoding="utf-8"))
            stamp = str(data.get("generated_utc") or "")
        except (OSError, ValueError):
            stamp = ""
        candidates.append((stamp, child))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1].name))
    return candidates[-1][1]


def _print_tracker_summary(manifest: Mapping[str, Any]) -> None:
    den = manifest.get("denominators") or {}
    trk = manifest.get("tracker") or {}
    td = trk.get("denominators") or {}
    meas = trk.get("measures") or {}
    pf = trk.get("per_field") or {}
    fi = manifest.get("folder_integrity_summary") or {}
    props = manifest.get("proposal_counts") or {}
    prov = manifest.get("provenance_sources") or {}

    print("\n=== LEGACY METADATA RECONCILIATION SUMMARY (READ-ONLY) ===")
    print(f"  Run ID:           {manifest.get('run_id', '')}")
    print(f"  Scope:            {manifest.get('scope', 'all')}  |  Durable decision: False  |  Mutations: 0")
    print(
        f"  Sources:          DB(v{prov.get('db_schema_version')})  "
        f"Sheet={'live' if prov.get('live_sheet_inspected') else 'offline'}  "
        f"Drive={'live' if prov.get('live_drive_inspected') else 'db_snapshot'}  "
        f"BPM-type={prov.get('bpm_type_method', 'not_run')}"
    )
    print(
        f"  Network reads:    total={manifest.get('network_requests', 0)}  "
        f"(sheet={(manifest.get('network_telemetry') or {}).get('sheet_read_calls', 0)}, "
        f"aux={(manifest.get('network_telemetry') or {}).get('auxiliary_tab_read_calls', 0)}, "
        f"drive={(manifest.get('network_telemetry') or {}).get('drive_read_calls', 0)})  |  "
        f"mutations={manifest.get('mutation_requests', 0)}"
    )
    print(
        f"  Denominators:     union={den.get('inventory_total_union_ids', 0)}  "
        f"db={den.get('db_tracks_total', 0)}  "
        f"sheet_rows={den.get('sheet_rows_nonblank', 0)}  "
        f"sheet_unique={den.get('sheet_unique_ids', 0)}  "
        f"scoped={td.get('scoped_tracks', 0)}"
    )
    print(
        f"  Audit Progress:   audited_fields={td.get('total_audited_existing_fields', 0)}"
        f"/{td.get('total_eligible_existing_fields', 0)}  "
        f"fully_reviewed_tracks={td.get('tracks_fully_reviewed_present_fields', 0)}"
        f"/{td.get('scoped_tracks', 0)}  "
        f"missing_backlog={td.get('total_missing_backlog_fields', 0)}"
    )
    print(
        f"  Measures:         historical_populated={meas.get('historical_evidence_coverage_tracks', 0)}  "
        f"current_supported={meas.get('current_authority_supported_tracks', 0)}  "
        f"verified_writes={meas.get('live_verified_writes_executed', 0)}  "
        f"verified_moves={meas.get('live_verified_moves_executed', 0)}"
    )
    print("\n  Per-Field Coverage (Side by Side):")
    print("  Field     Pres  Miss  Lock  Supp  Prov  Corr  Conf  Unsp  Hold  RegP  TypeR")
    for fname in CORE_FIELDS:
        m = pf.get(fname) or {}
        print(
            f"  {fname:<9} {m.get('present_nonplaceholder', 0):<5} "
            f"{m.get('missing_backlog', 0):<5} {m.get('preserve_manual', 0):<5} "
            f"{m.get('retain_supported', 0):<5} {m.get('retain_provisional', 0):<5} "
            f"{m.get('propose_correction', 0):<5} {m.get('review_conflict', 0):<5} "
            f"{m.get('review_unsupported', 0):<5} {m.get('hold_integrity', 0):<5} "
            f"{m.get('proposed_state_registrations', 0):<5} {m.get('type_only_repairs', 0):<5}"
        )

    obs = fi.get("observed_placements") or {}
    print(
        f"\n  Folder Integrity: vault_ok={fi.get('vault_correct_total', 0)}  "
        f"vault_wrong={fi.get('vault_incorrect_total', 0)}  "
        f"source_pending={obs.get('source_still_pending', 0)}  "
        f"conflict={obs.get('membership_conflict', 0)}  "
        f"unknown={obs.get('membership_unknown', 0)}"
    )
    print(
        f"  Proposals (advisory): corrections={props.get('substantive_or_alias_correction_candidates', 0)}  "
        f"bpm_type_repairs={props.get('bpm_type_only_repair_candidates', 0)}  "
        f"registrations={props.get('state_registration_proposals', 0)}  "
        f"move_candidates={props.get('executable_move_candidates', 0)}"
    )
    gate = manifest.get("pilot_gate_evaluation") or {}
    print(f"  Release Gate:     {gate.get('gate_status', 'ADVISORY')} (labelled_sample={gate.get('sample_size_labelled_fields', 0)})")


@progress_operation("Legacy metadata audit (read-only)", operation_name="legacy_audit")
def run_legacy_audit(
    config: Any,
    db: Any,
    *,
    scope: str = "all",
    file_ids: Optional[Sequence[str]] = None,
    ids_file: Optional[pathlib.Path | str] = None,
    run_id: Optional[str] = None,
    previous_audit: Optional[pathlib.Path | str] = None,
    live_sheet: bool = False,
    live_drive: bool = False,
    tab: str = "Tracks",
    max_sheet_rows: int = 0,
    pilot_sample_size: int = 40,
    redact_public: bool = False,
    export: bool = True,
    export_dir: Optional[pathlib.Path | str] = None,
    sheets_override: Any = None,
    drive_override: Any = None,
) -> Dict[str, Any]:
    """Run read-only Legacy Baseline Inventory, Field Reconciliation, and Folder Integrity."""
    prog = current_progress()
    if prog:
        prog.begin_stage("inventory", total=None)

    selected = [str(f).strip() for f in (file_ids or []) if str(f).strip()]
    if ids_file:
        selected.extend(_load_ids_file(ids_file))
    selected_clean = sorted(set(selected)) or None

    sheets_reader = sheets_override
    if sheets_reader is None and live_sheet:
        sheets_reader = _resolve_read_only_sheets(config)

    drive_reader = drive_override
    if drive_reader is None and live_drive:
        drive_reader = _resolve_read_only_drive(config)

    if prog:
        prog.begin_stage("reconciliation", total=len(selected_clean) if selected_clean else None)

    result = execute_legacy_audit_workflow(
        db,
        config,
        sheets_reader=sheets_reader,
        drive_reader=drive_reader,
        scope=scope,
        selected_file_ids=selected_clean,
        run_id=run_id,
        previous_reconciliation_path=previous_audit,
        export=export,
        export_dir=export_dir,
        redact_public=redact_public,
        pilot_sample_size=pilot_sample_size,
        max_sheet_rows=max_sheet_rows,
        tab=tab,
        inspect_raw_bpm_types=bool(sheets_reader is not None),
        base_sha=_git_head_sha(),
        app_version=__version__,
    )

    manifest = result["manifest"]
    _print_tracker_summary(manifest)
    exp = result.get("exported_files") or {}
    if exp.get("run_dir"):
        print(f"  Export directory: {exp['run_dir']}")
        print(f"  Manifest digest:  {manifest.get('manifest_sha256', '')}")
    if manifest.get("checkpoint_path"):
        print(f"  Checkpoint file:  {manifest['checkpoint_path']} (NOT a durable decision)")
    print("  Next step:        musicvault legacy-review  (inspect findings read-only)")
    return result


def run_legacy_review(
    config: Any,
    *,
    audit_dir: Optional[pathlib.Path | str] = None,
    export_dir: Optional[pathlib.Path | str] = None,
    disposition: str = "",
    field: str = "",
    flag: str = "",
    limit: int = 25,
) -> Dict[str, Any]:
    """Read-only review viewer over the latest (or specified) Legacy Audit export."""
    if audit_dir:
        target_dir = pathlib.Path(audit_dir)
    else:
        resolved = resolve_export_dir(config=config, override=export_dir, create=False)
        target_dir = _discover_latest_audit_dir(pathlib.Path(resolved["path"]))
        if target_dir is None:
            print("[!] No legacy audit export found. Run `musicvault legacy-audit` first.")
            return {"status": "not_found", "items": []}

    man_path = target_dir / "audit_manifest.json"
    rev_path = target_dir / "user_review_list.json"
    fld_path = target_dir / "field_reconciliation.json"
    if not man_path.exists():
        print(f"[!] Audit manifest not found in {target_dir}")
        return {"status": "invalid_dir", "items": []}

    manifest = json.loads(man_path.read_text(encoding="utf-8"))
    _print_tracker_summary(manifest)

    delta = manifest.get("cross_run_delta") or {}
    if delta.get("has_previous_baseline"):
        print(
            f"\n  Cross-run delta:  compared={delta.get('deduplicated_pairs_compared', 0)}  "
            f"unchanged={delta.get('unchanged_pairs', 0)}  "
            f"improved={delta.get('improved_pairs', 0)}  "
            f"regressions={delta.get('regression_count', 0)}"
        )

    if fld_path.exists() and (disposition or field or flag):
        records = list((json.loads(fld_path.read_text(encoding="utf-8")) or {}).get("field_records") or [])
    elif rev_path.exists():
        records = list((json.loads(rev_path.read_text(encoding="utf-8")) or {}).get("items") or [])
    else:
        records = []

    disp_f = str(disposition or "").strip().upper()
    field_f = str(field or "").strip().lower()
    flag_f = str(flag or "").strip().lower()

    filtered: List[Dict[str, Any]] = []
    for r in records:
        if disp_f and str(r.get("disposition") or "").upper() != disp_f:
            continue
        if field_f and str(r.get("field") or "").lower() != field_f:
            continue
        if flag_f:
            r_flags = r.get("flags") or []
            if isinstance(r_flags, str):
                if flag_f not in r_flags.lower():
                    continue
            elif not any(flag_f in str(x).lower() for x in r_flags):
                continue
        filtered.append(r)

    shown = filtered[: max(1, int(limit or 25))]
    print(f"\n  Showing {len(shown)} of {len(filtered)} matching item(s) from {target_dir}:")
    for idx, item in enumerate(shown, start=1):
        fname = item.get("filename") or item.get("name") or item.get("file_id") or ""
        old_v = item.get("old_value") if "old_value" in item else item.get("raw_prior_value", "")
        new_v = item.get("proposed_value", "")
        why = item.get("why") or "; ".join(item.get("reasons") or [])
        print(
            f"  {idx:>2}. [{item.get('disposition')}] {item.get('field')}: "
            f"'{old_v}' -> '{new_v}'  |  {fname[:40]}  |  {why[:70]}"
        )

    return {
        "status": "ok",
        "audit_dir": str(target_dir),
        "manifest": manifest,
        "total_matching": len(filtered),
        "items": shown,
    }


@progress_operation("Legacy reconciliation proposal preview (read-only)", operation_name="legacy_reconcile_preview")
def run_legacy_reconcile_preview(
    config: Any,
    db: Any,
    *,
    surface: str = "state-registration",
    scope: str = "all",
    file_ids: Optional[Sequence[str]] = None,
    ids_file: Optional[pathlib.Path | str] = None,
    fields: Optional[Sequence[str]] = None,
    include_aliases: bool = True,
    max_rows: int = 25,
    label: str = "legacy_reconcile",
    tab: str = "Tracks",
    live_sheet: bool = False,
    live_drive: bool = False,
    export_dir: Optional[pathlib.Path | str] = None,
    sheets_override: Any = None,
    drive_override: Any = None,
) -> Dict[str, Any]:
    """Generate one strictly separated, digest-bound read-only proposal queue (never executes!).

    Surfaces:
    - ``state-registration``: metadata-only DB state registration plan (no Sheet display changes)
    - ``metadata-corrections``: standard ``v2.2.7_sheet_batch_queue`` for eligible Tracks 4-field corrections
    - ``bpm-type-repair``: delegates directly to v2.2.8.1 ``audit_bpm_cell_types`` + ``build_bpm_type_repair_queue``
    - ``folder-integrity``: separates observed placement from parent-route move / create-on-execute candidates
    """
    selected = [str(f).strip() for f in (file_ids or []) if str(f).strip()]
    if ids_file:
        selected.extend(_load_ids_file(ids_file))
    selected_clean = sorted(set(selected)) or None

    surf = str(surface or "state-registration").strip().lower()
    resolved_exp = resolve_export_dir(config=config, override=export_dir, create=True)
    exp_root = pathlib.Path(resolved_exp["path"])

    if surf == "bpm-type-repair":
        reader = sheets_override or _resolve_read_only_sheets(config)
        sheet_id = str(getattr(config, "sheet_id", "") or "")
        audit = audit_bpm_cell_types(reader, sheet_id, tab=tab, db=db)
        queue = build_bpm_type_repair_queue(
            audit,
            selected_file_ids=selected_clean,
            max_rows=min(max(1, int(max_rows)), 25),
            label=label or "bpm_type_repair",
        )
        qpath = _write_json_file(config, "bpm_type_repair_queue", queue)
        print(f"Surface:       bpm-type-repair (delegated to v2.2.8.1 contract, READ-ONLY)")
        print(f"Queue file:    {qpath}")
        print(f"Queue digest:  {queue.get('queue_sha256', '')}")
        print(f"Batches/Rows:  {queue.get('counts', {}).get('batches', 0)} / {queue.get('counts', {}).get('rows', 0)}")
        return {"surface": surf, "status": queue.get("status", "ok"), "queue_path": str(qpath), "queue": queue}

    need_sheet = bool(live_sheet or sheets_override is not None or surf == "metadata-corrections")
    sheets_reader = sheets_override
    if sheets_reader is None and need_sheet:
        sheets_reader = _resolve_read_only_sheets(config)
    drive_reader = drive_override
    if drive_reader is None and live_drive:
        drive_reader = _resolve_read_only_drive(config)

    audit_bundle = execute_legacy_audit_workflow(
        db,
        config,
        sheets_reader=sheets_reader,
        drive_reader=drive_reader,
        scope=scope,
        selected_file_ids=selected_clean,
        export=False,
        export_dir=exp_root,
        tab=tab,
        base_sha=_git_head_sha(),
        app_version=__version__,
    )

    if surf == "state-registration":
        plan = build_state_registration_plan(
            audit_bundle["reconciliation"],
            selected_file_ids=selected_clean,
            max_items=min(max(1, int(max_rows)), 25),
        )
        ppath = exp_root / f"legacy_state_registration_plan_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
        ppath.write_text(json.dumps(plan, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
        print("Surface:       state-registration (metadata-only DB proposal, READ-ONLY)")
        print(f"Plan file:     {ppath}")
        print(f"Plan digest:   {plan['plan_sha256']}")
        print(f"Selected:      {len(plan['items'])} of {plan['total_eligible']} eligible")
        return {"surface": surf, "status": "ok", "plan_path": str(ppath), "plan": plan}

    if surf == "metadata-corrections":
        sheet_inv = audit_bundle.get("sheet_inventory") or {"status": "unavailable"}
        queue = build_legacy_correction_sheet_queue(
            audit_bundle["reconciliation"],
            sheet_inv,
            selected_file_ids=selected_clean,
            allowed_fields=fields or None,
            include_alias_normalizations=bool(include_aliases),
            max_rows=min(max(1, int(max_rows)), 25),
            label=label or "legacy_correction",
        )
        qpath = exp_root / f"sheet_batch_queue_{__version__}_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}.json"
        qpath.write_text(json.dumps(queue, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
        print("Surface:       metadata-corrections (standard v2.2.7 Sheet batch queue, READ-ONLY)")
        print(f"Queue file:    {qpath}")
        print(f"Queue digest:  {queue.get('queue_sha256', '')}")
        print(f"Batches/Rows:  {queue.get('counts', {}).get('batches', 0)} / {queue.get('counts', {}).get('rows', 0)}")
        print("Next step:     musicvault sheet-batches --action preview --queue-path <Queue file>")
        return {"surface": surf, "status": queue.get("status", "ok"), "queue_path": str(qpath), "queue": queue}

    if surf == "folder-integrity":
        fi = audit_bundle["folder_integrity"]
        out_path = exp_root / f"legacy_folder_integrity_preview_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
        out_path.write_text(json.dumps(fi, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
        s = fi["summary"]
        print("Surface:       folder-integrity (observed placement vs move candidates, READ-ONLY)")
        print(f"Report file:   {out_path}")
        print(
            f"Observed:      vault_ok={s['vault_correct_total']}  vault_wrong={s['vault_incorrect_total']}  "
            f"move_candidates={s['executable_move_candidates_count']}  "
            f"missing_folders={s['create_on_execute_missing_folder_proposals_count']}"
        )
        print("Next step:     Use `musicvault parent-plan` / `master-parent-plan` for live guarded routing.")
        return {"surface": surf, "status": "ok", "report_path": str(out_path), "folder_integrity": fi}

    raise ValueError(f"Unknown legacy-reconcile-preview surface: {surface}")


@progress_operation("Standard vs Legacy audit reconciliation (read-only)", operation_name="audit_reconcile")
def run_audit_reconcile(
    config: Any,
    db: Any,
    *,
    scope: str = "all",
    file_ids: Optional[Sequence[str]] = None,
    ids_file: Optional[pathlib.Path | str] = None,
    tab: str = "Tracks",
    live_sheet: bool = False,
    live_drive: bool = False,
    parent_folder_id_map_file: Optional[pathlib.Path | str] = None,
    export: bool = True,
    export_dir: Optional[pathlib.Path | str] = None,
    sheets_override: Any = None,
    drive_override: Any = None,
) -> Dict[str, Any]:
    """Run exact-ID reconciliation of Standard Audit, Legacy Audit, Guarded Executor & Vault Folder Ambiguity."""
    from ..core.audit_reconcile import reconcile_standard_and_legacy_audits

    selected = [str(f).strip() for f in (file_ids or []) if str(f).strip()]
    if ids_file:
        selected.extend(_load_ids_file(ids_file))
    selected_clean = sorted(set(selected)) or None

    user_map: Optional[Dict[str, str]] = None
    if parent_folder_id_map_file:
        raw_map = json.loads(pathlib.Path(parent_folder_id_map_file).read_text(encoding="utf-8"))
        if isinstance(raw_map, Mapping):
            user_map = {str(k): str(v) for k, v in raw_map.items()}

    sheets_reader = sheets_override
    if sheets_reader is None and live_sheet:
        sheets_reader = _resolve_read_only_sheets(config)
    drive_reader = drive_override
    if drive_reader is None and live_drive:
        drive_reader = _resolve_read_only_drive(config)

    report = reconcile_standard_and_legacy_audits(
        db,
        config,
        sheets_reader=sheets_reader,
        drive_reader=drive_reader,
        parent_folder_id_map=user_map,
        scope=scope,
        file_ids=selected_clean,
        tab=tab,
        export=export,
        export_dir=export_dir,
    )
    dp = report["denominator_parity"]
    s = report["summary"]
    va = report["vault_folder_ambiguity"]["summary"]
    print("\n=== STANDARD vs LEGACY vs EXECUTOR RECONCILIATION (READ-ONLY) ===")
    print(
        f"  Exact IDs:        union={dp['reconciled_exact_ids_total']}  "
        f"standard={dp['standard_audit_total']}  legacy={dp['legacy_audit_total']}  "
        f"overlap={dp['exact_id_overlap']}"
    )
    print(
        f"  Readiness:        core={s['core_ready']}  class_ready={s['classification_ready']}  "
        f"route_ready={s['route_ready']}  dest_held={s['classification_ready_but_destination_held']}  "
        f"executor_ready={s['guarded_executor_ready']}"
    )
    print(
        f"  Legacy vs Std:    legacy_parent_ready={s['legacy_parent_only_ready']}  "
        f"legacy_moves={s['legacy_move_candidates']}  reg_proposals={s['registration_proposal_tracks']}  "
        f"stale_path={s['stale_path_or_status_tracks']}  no_state={s['historical_without_state_tracks']}"
    )
    print(
        f"  Vault Folders:    exists={va['deterministic_exists']}  mapped={va['resolved_by_user_map']}  "
        f"ambiguous={va['genuine_ambiguous']}  missing={va['verified_missing']}  "
        f"create_previews={va['create_on_execute_previews']}"
    )
    if report.get("exported_files", {}).get("dir"):
        print(f"  Export directory: {report['exported_files']['dir']}")
        print(f"  Report digest:    {report['report_sha256']}")
    return report
