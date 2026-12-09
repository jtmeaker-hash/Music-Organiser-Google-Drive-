"""v2.2.3 production CLI actions shared by the interactive menu and ``musicvault`` commands.

Every action here is read-only unless its name says otherwise, and every mutation still requires an
explicit approval value plus a journal. Keeping one implementation for both front ends is what makes
the menu audit meaningful: a menu action and its CLI subcommand cannot drift apart.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from ..config import Config
from ..core import live_progress
from ..core.live_progress import progress_operation
from ..db import Database
from .formatting import export_safe_json


# ---------------------------------------------------------------------------
# Service and Sheet helpers
# ---------------------------------------------------------------------------


def _mask(file_id: Any, verbose: bool = False) -> str:
    text = str(file_id or "")
    return text if verbose or len(text) <= 12 else f"{text[:6]}…{text[-4:]}"


def _resolve_drive(config: Config, override: Optional[Any] = None):
    from .commands import _resolve_drive_service

    return _resolve_drive_service(config, override)


def _resolve_sheets(config: Config, override: Optional[Any] = None):
    from .commands import _resolve_sheets_service

    return _resolve_sheets_service(config, override)


def _resolve_controlled_sheets(config: Config, override: Optional[Any] = None):
    if override is not None:
        return override
    from ..auth import GoogleAuthManager
    from ..services.sheets import ControlledSheetsService

    creds = GoogleAuthManager(config).get_credentials()
    if not creds:
        raise RuntimeError("Google authentication is required for a controlled Sheets write.")
    return ControlledSheetsService(creds)


def _read_tracks_sheet(config: Config, sheets: Any) -> Dict[str, Any]:
    from ..services.sheets import _col_letter, validate_and_index_tracks_sheet

    header = sheets.fetch_header_row(config.sheet_id, "Tracks!1:1")
    last_col = _col_letter(max(27, len(header)))
    rows = sheets.fetch_master_rows(config.sheet_id, f"Tracks!A2:{last_col}")
    index = validate_and_index_tracks_sheet(header, rows)
    raw_by_num = {
        i + 2: [str(cell) if cell is not None else "" for cell in row]
        for i, row in enumerate(rows)
    }
    return {"index": index, "raw_by_num": raw_by_num, "header": header, "rows": rows}


def _live_track_counter(**counters: int):
    """Per-track callback for core planners: feeds the active live-progress operation."""

    def _callback(index: int, total: int, file_id: str) -> None:
        live = live_progress.current()
        if live is None:
            return
        if total and live.total != total:
            live.set_total(total)
        live.item(str(file_id), counters=counters or None)

    return _callback


def _live_stage(stage: str, *, total: Optional[int] = None) -> None:
    live = live_progress.current()
    if live is not None:
        live.set_stage(stage, total=total if total is not None else live.total)


def _progress_line(snapshot: Mapping[str, Any]) -> None:
    """One compact, Termux-readable progress line (no full-screen redraw)."""
    live = live_progress.current()
    if live is not None:
        reported: Dict[str, Any] = {
            "processed": snapshot.get("completed"),
            "counters": {
                "recovered": int(snapshot.get("moved") or 0),
                "held": int(snapshot.get("held") or 0),
                "failed": int(snapshot.get("failed") or 0),
                "skipped": int(snapshot.get("skipped") or 0),
            },
            "name": f"batch {snapshot.get('current_batch')}/{snapshot.get('batch_total')}",
        }
        if snapshot.get("total") is not None:
            reported["total"] = snapshot.get("total")
        live.set_progress(**reported)
    eta = snapshot.get("eta_seconds")
    eta_text = "?" if eta is None else f"{int(eta)}s"
    print(
        f"  [{snapshot.get('current_batch')}/{snapshot.get('batch_total')}] "
        f"{snapshot.get('completed')}/{snapshot.get('total')} "
        f"moved={snapshot.get('moved')} held={snapshot.get('held')} "
        f"failed={snapshot.get('failed')} skipped={snapshot.get('skipped')} "
        f"ETA={eta_text}"
    )


def _write_json(path: Optional[Path], payload: Any, config: Config) -> None:
    if not path:
        return
    export_safe_json(path, payload, config.known_secrets())
    print(f"[✓] Wrote {path}")


# ---------------------------------------------------------------------------
# Master parent organisation
# ---------------------------------------------------------------------------


@progress_operation("Parent planning", operation_name="parent_plan")
def run_master_parent_plan(
    config: Config,
    db: Database,
    *,
    mode: str = "pilot",
    limit: Optional[int] = None,
    scope: str = "all",
    field_level: bool = True,
    file_ids: Optional[Sequence[str]] = None,
    export_json: Optional[Path] = None,
    verbose: bool = False,
    drive_override: Optional[Any] = None,
    sheets_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """Read-only whole-library parent organisation preview (one approval, internal batches)."""
    from ..core.manual_state import build_manual_snapshot
    from ..core.master_parent import build_master_parent_plan

    drive = _resolve_drive(config, drive_override)
    if drive is None:
        print("[✗] Google authentication is required to build a parent organisation plan.")
        return {"mode": "error", "error": "authentication_required"}
    sheets = _resolve_sheets(config, sheets_override)
    if sheets is None:
        raise RuntimeError(
            "Google authentication is required to read the Tracks sheet; manual authority is never "
            "assumed from an unread Sheet."
        )
    manual_snapshot = build_manual_snapshot(
        db,
        sheets=sheets,
        spreadsheet_id=config.sheet_id,
        file_ids=list(file_ids) if file_ids else None,
    )
    plan = build_master_parent_plan(
        config,
        db,
        drive,
        mode=mode,
        limit=limit,
        scope=scope,
        file_ids=list(file_ids) if file_ids else None,
        manual_snapshot=manual_snapshot,
        field_level=field_level,
    )
    counts = plan.get("counts") or {}
    print("\n=== MASTER PARENT ORGANISATION PLAN (READ-ONLY) ===")
    print(f"  Mode / scope:               {mode} / {scope}")
    print(f"  Evaluated candidates:       {counts.get('evaluated', 0)}")
    print(f"  Eligible / listed:          {counts.get('eligible', 0)} / {counts.get('items', 0)}")
    print(f"  Source→Vault / Vault fix:   {counts.get('source_to_vault', 0)} / {counts.get('vault_correction', 0)}")
    print(f"  Already correct:            {counts.get('already_correct', 0)}")
    print(f"  Holds / deferred:           {counts.get('holds', 0)} / {counts.get('deferred', 0)}")
    print(f"  Missing folders proposed:   {counts.get('proposed_folders', 0)}")
    print(f"  Field-level eligibility:    {'on' if field_level else 'off (legacy gate)'}")
    print(f"  Master digest:              {plan.get('plan_sha256')}")
    print(f"  Internal batch size:        {plan.get('hard_cap_items')} files (automatic)")
    for item in (plan.get("items") or [])[:15]:
        print(
            f"    {item.get('route_kind')}: {_mask(item.get('file_id'), verbose)} → "
            f"{item.get('destination_name') or item.get('destination_parent_id')}"
        )
    for folder in plan.get("proposed_folders") or []:
        print(f"    folder to create (approval required): {folder.get('path')} ({len(folder.get('file_ids') or [])} file(s))")
    for hold in (plan.get("holds") or [])[:8]:
        print(f"    held {_mask(hold.get('file_id'), verbose)}: {hold.get('reason')}")
    if counts.get("holds_by_reason"):
        print("  Primary hold reasons:")
        for reason, number in sorted((counts.get("holds_by_reason") or {}).items(), key=lambda kv: -kv[1])[:12]:
            print(f"    {reason}: {number}")
    print("  [!] Preview only. Approval is bound to the digest and the exact file IDs.")
    _write_json(export_json, plan, config)
    return plan


@progress_operation("Parent execution", operation_name="parent_execute")
def run_master_parent_execute(
    config: Config,
    db: Database,
    *,
    plan_path: Optional[Path],
    confirm_sha256: str,
    approve_file_ids: Optional[Sequence[str]] = None,
    approve_folder_keys: Optional[Sequence[str]] = None,
    journal_path: Optional[Path] = None,
    batch_size: int = 25,
    drive_override: Optional[Any] = None,
    sheets_override: Optional[Any] = None,
    show_progress: bool = True,
) -> Dict[str, Any]:
    """Execute an approved master parent plan in automatic internal batches."""
    from ..core.manual_state import build_manual_snapshot
    from ..core.master_parent import execute_master_parent_plan

    if plan_path is None or not Path(plan_path).is_file():
        raise RuntimeError("master-parent-execute requires an existing --plan JSON file.")
    if not str(confirm_sha256 or "").strip():
        raise RuntimeError("master-parent-execute requires --confirm-sha256 of the approved master plan.")
    if journal_path is None:
        raise RuntimeError("master-parent-execute requires --journal.")
    plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    if str(plan.get("execution_mode") or "") != "master":
        raise RuntimeError(
            "master-parent-execute requires a master plan. Use parent-route-batch-execute for a "
            "single bounded 25-file plan."
        )
    drive = _resolve_drive(config, drive_override)
    if drive is None:
        return {"mode": "error", "error": "authentication_required"}
    sheets = _resolve_sheets(config, sheets_override)
    if sheets is None:
        raise RuntimeError(
            "Google authentication is required to re-read the Tracks sheet before executing."
        )
    ids = [str(i.get("file_id") or "") for i in plan.get("items") or []]
    ids += [str(p.get("file_id") or "") for p in plan.get("folder_proposals") or []]
    snapshot = build_manual_snapshot(
        db, sheets=sheets, spreadsheet_id=config.sheet_id, file_ids=sorted(set(ids))
    )
    result = execute_master_parent_plan(
        config,
        db,
        drive,
        plan,
        str(confirm_sha256).strip(),
        approve_file_ids=list(approve_file_ids) if approve_file_ids else None,
        approve_folder_keys=list(approve_folder_keys) if approve_folder_keys else None,
        batch_size=int(batch_size),
        journal_path=Path(journal_path),
        sheets=sheets,
        manual_snapshot=snapshot,
        progress_callback=_progress_line if show_progress else None,
    )
    counts = result.get("counts") or {}
    print("\n=== MASTER PARENT ORGANISATION EXECUTION ===")
    print(f"  Journal / status:           {result.get('manifest_id')} / {result.get('status')}")
    print(f"  Batches:                    {result.get('batches')} (internal, ≤25 files)")
    print(f"  Moved / already correct:    {counts.get('moved', 0)} / {counts.get('already_correct', 0)}")
    print(f"  Held / failed / unknown:    {counts.get('held', 0)} / {counts.get('failed', 0)} / {counts.get('unknown', 0)}")
    print(f"  Pending (resume):           {counts.get('pending', 0)}")
    folder_report = result.get("folder_creation") or {}
    if folder_report.get("status") not in (None, "", "not_requested"):
        print(f"  Folder creation:            {folder_report.get('status')}")
    if result.get("needs_reconcile"):
        print("  [!] Unknown outcomes are never retried. Reconcile from the journal first.")
    if result.get("needs_local_repair"):
        print(f"  [!] Local repair needed: {len(result['needs_local_repair'])} file(s)")
    if result.get("progress", {}).get("resume_available"):
        print("  [i] Resume is available: run the same approved plan again.")
    return result


@progress_operation("Parent reconciliation", operation_name="parent_reconcile")
def run_master_parent_reconcile(
    config: Config,
    db: Database,
    *,
    manifest_id: str,
    journal_path: Optional[Path] = None,
    drive_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """Read-back reconciliation of unresolved master items. Never mutates Drive."""
    from ..core.master_parent import reconcile_master_parent_journal

    drive = _resolve_drive(config, drive_override)
    if drive is None:
        return {"mode": "error", "error": "authentication_required"}
    result = reconcile_master_parent_journal(
        config, db, drive, str(manifest_id), journal_path=journal_path
    )
    print("\n=== MASTER PARENT RECONCILIATION (READ-BACK ONLY) ===")
    print(f"  Journal / status:           {result.get('manifest_id')} / {result.get('status')}")
    for entry in result.get("resolved") or []:
        print(
            f"    {_mask(entry.get('file_id'))}: {entry.get('previous_state')} → "
            f"{entry.get('state')} ({entry.get('detail')})"
        )
    print("  [!] No file was moved and no unknown outcome was retried.")
    return result


@progress_operation("Parent rollback", operation_name="parent_rollback")
def run_master_parent_rollback(
    config: Config,
    db: Database,
    *,
    manifest_id: str,
    confirm_sha256: str = "",
    journal_path: Optional[Path] = None,
    export_json: Optional[Path] = None,
    drive_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """Preview or execute the journal-bound rollback of every confirmed master batch."""
    from ..core.master_parent import (
        build_master_parent_rollback,
        execute_master_parent_rollback,
    )

    plan = build_master_parent_rollback(db, str(manifest_id or ""))
    print("\n=== MASTER PARENT ROLLBACK (PREVIEW) ===")
    print(f"  Rollback items:             {len(plan.get('items') or [])}")
    print(f"  Batches:                    {len(plan.get('tasks') or [])}")
    print(f"  Rollback digest:            {plan.get('plan_sha256')}")
    for item in (plan.get("items") or [])[:10]:
        print(
            f"    {_mask(item.get('file_id'))}: {item.get('current_parent_id')} → "
            f"{item.get('original_parent_id')} ({item.get('restore_kind')})"
        )
    payload: Dict[str, Any] = plan
    if str(confirm_sha256 or "").strip():
        drive = _resolve_drive(config, drive_override)
        if drive is None:
            raise RuntimeError("Google authentication is required to execute a rollback.")
        result = execute_master_parent_rollback(
            config,
            db,
            drive,
            plan,
            str(confirm_sha256).strip(),
            journal_path=journal_path,
        )
        payload = {"plan": plan, "apply": result}
        print("\n=== MASTER PARENT ROLLBACK (APPLY) ===")
        print(f"  Status / restored:          {result.get('status')} / {result.get('restored')}")
    else:
        print("  [!] Preview only. Pass --confirm-sha256 to execute exactly this digest.")
    _write_json(export_json, payload, config)
    return payload


# ---------------------------------------------------------------------------
# Master Sheet writes
# ---------------------------------------------------------------------------


@progress_operation("Sheet planning", operation_name="sheet_plan")
def run_master_sheet_plan(
    config: Config,
    db: Database,
    *,
    fields: str = "all",
    catalogue_only: bool = False,
    export_json: Optional[Path] = None,
    sheets_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """One read-only whole-library Sheet write preview. Zero cloud writes."""
    from ..core.master_sheets import build_master_sheet_plan, summarize_master_sheet_plan

    sheets = _resolve_sheets(config, sheets_override)
    if sheets is None:
        raise RuntimeError("Google authentication is required to preview Sheet writes.")
    read = _read_tracks_sheet(config, sheets)
    plan = build_master_sheet_plan(
        db,
        config,
        read["index"],
        fields=fields,
        raw_rows_by_num=read["raw_by_num"],
        catalogue_only=catalogue_only,
    )
    summary = summarize_master_sheet_plan(plan)
    print("\n=== MASTER SHEET WRITE PREVIEW (READ-ONLY) ===")
    print(f"  Field selection:            {summary['field_selection']} ({', '.join(summary['writable_fields'])})")
    print(f"  Rows / cells / fields:      {summary['rows']} / {summary['cells']} / {summary['metadata_fields']}")
    print(f"  Supporting review cells:    {summary['review_cells']} (not counted as metadata recovered)")
    print(f"  Internal batches (≤50):     {summary['batches']}")
    print(f"  Field counts:               {summary['field_counts']}")
    print(f"  Master digest:              {summary['plan_sha256']}")
    print(f"  Preview digest:             {summary['preview_sha256']}")
    outcomes = plan.get("outcomes") or {}
    if outcomes:
        print("  Metadata outcomes:")
        print(f"    Existing metadata transferred: {outcomes.get('existing_metadata_transferred', 0)}")
        print(f"    Newly resolved metadata:       {outcomes.get('newly_resolved_metadata', 0)}")
        print(f"    Confidence upgrades:           {outcomes.get('confidence_upgrades', 0)}")
        print(f"    Corrections:                   {outcomes.get('corrections', 0)}")
        print(
            f"    Supporting review cells:       {outcomes.get('supporting_review_cells', 0)} "
            "(not metadata recovered)"
        )
        held_reasons = outcomes.get("authority_held_by_reason") or {}
        held_total = int(outcomes.get("authority_held_fields", 0) or 0)
        if held_total:
            detail = ", ".join(
                f"{name}={count}"
                for name, count in sorted(held_reasons.items())
                if count
            )
            print(f"    Held by durable authority:     {held_total} ({detail})")
        print("  Why each field was or was not proposed:")
        for field_name, stats in (outcomes.get("field_outcomes") or {}).items():
            blocked = {k: v for k, v in (stats.get("blocked") or {}).items() if v}
            print(
                f"    {field_name:<10} proposed {stats.get('proposed', 0)} | "
                f"already in Sheet {stats.get('already_in_sheet', 0)} | "
                f"blocked {blocked or '{}'}"
            )
    holds = plan.get("holds") or {}
    print(f"  Terms-held fields:          {holds.get('terms_held_fields', 0)}")
    terms_families = outcomes.get("terms_held_by_family") or {}
    if terms_families:
        print(
            "  Terms-held candidates:      "
            + ", ".join(f"{name} {count}" for name, count in terms_families.items())
        )
    print(f"  Held for review:            {len(holds.get('low_or_conflict_held_sample') or [])}")
    print("  [!] Preview only. Nothing was written to Google Sheets.")
    _write_json(export_json, plan, config)
    return plan


@progress_operation("Sheet execution", operation_name="sheet_execute")
def run_master_sheet_execute(
    config: Config,
    db: Database,
    *,
    plan_path: Optional[Path],
    confirm_sha256: str,
    journal_path: Optional[Path] = None,
    batch_size: int = 50,
    sheets_override: Optional[Any] = None,
    controlled_sheets_override: Optional[Any] = None,
    show_progress: bool = True,
) -> Dict[str, Any]:
    """Execute one approved whole-library Sheet plan in automatic ≤50-row batches."""
    from ..core.master_sheets import execute_master_sheet_plan

    if plan_path is None or not Path(plan_path).is_file():
        raise RuntimeError("master-sheet-execute requires an existing --plan JSON file.")
    if not str(confirm_sha256 or "").strip():
        raise RuntimeError("master-sheet-execute requires --confirm-sha256 of the approved plan.")
    if journal_path is None:
        raise RuntimeError("master-sheet-execute requires --journal.")
    plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    read_sheets = _resolve_sheets(config, sheets_override)
    if read_sheets is None:
        raise RuntimeError("Google authentication is required to read the Tracks sheet before writing.")
    controlled = _resolve_controlled_sheets(config, controlled_sheets_override)
    read = _read_tracks_sheet(config, read_sheets)
    result = execute_master_sheet_plan(
        config,
        db,
        controlled,
        plan,
        str(confirm_sha256).strip(),
        sheet_index=read["index"],
        raw_rows_by_num=read["raw_by_num"],
        batch_size=int(batch_size),
        journal_path=Path(journal_path),
        progress_callback=_progress_line if show_progress else None,
    )
    counts = result.get("counts") or {}
    print("\n=== MASTER SHEET WRITE EXECUTION ===")
    print(f"  Journal / status:           {result.get('manifest_id')} / {result.get('status')}")
    print(f"  Batches:                    {result.get('batches')} (internal, ≤50 rows)")
    print(f"  Rows written / approved:    {counts.get('rows_written', 0)} / {counts.get('rows_approved', 0)}")
    print(f"  Metadata fields recovered:  {counts.get('metadata_fields_written', 0)}")
    print(f"  Supporting review cells:    {counts.get('supporting_cells_written', 0)}")
    print(f"  Fields by type:             {result.get('recovered_by_field')}")
    print(f"  Held / failed / pending:    {counts.get('held', 0)} / {counts.get('failed', 0)} / {counts.get('pending', 0)}")
    print("  [i] Review cells are supporting writes; only the metadata-field count is recovered metadata.")
    if result.get("progress", {}).get("resume_available"):
        print("  [i] Resume is available: run the same approved plan again.")
    return result


@progress_operation("Sheet rollback", operation_name="sheet_rollback")
def run_master_sheet_rollback(
    config: Config,
    db: Database,
    *,
    manifest_id: str,
    confirm_sha256: str = "",
    accept_manual_edit_overwrite: bool = False,
    export_json: Optional[Path] = None,
    sheets_override: Optional[Any] = None,
    controlled_sheets_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """Preview or execute the rollback of every batch recorded by a master Sheet journal."""
    from ..core.master_sheets import (
        build_master_sheet_rollback,
        execute_master_sheet_rollback,
    )

    plan = build_master_sheet_rollback(db, str(manifest_id or ""))
    print("\n=== MASTER SHEET ROLLBACK (PREVIEW) ===")
    print(f"  Batches / cells:            {len(plan.get('tasks') or [])} / {sum(t.get('cells', 0) for t in plan.get('tasks') or [])}")
    print(f"  Rollback digest:            {plan.get('plan_sha256')}")
    payload: Dict[str, Any] = plan
    if str(confirm_sha256 or "").strip():
        controlled = _resolve_controlled_sheets(config, controlled_sheets_override)
        result = execute_master_sheet_rollback(
            config,
            db,
            controlled,
            plan,
            str(confirm_sha256).strip(),
            accept_manual_edit_overwrite=accept_manual_edit_overwrite,
        )
        payload = {"plan": plan, "apply": result}
        print("\n=== MASTER SHEET ROLLBACK (APPLY) ===")
        print(f"  Status / cells restored:    {result.get('status')} / {result.get('cells_restored')}")
    else:
        print("  [!] Preview only. Pass --confirm-sha256 to execute exactly this digest.")
    _write_json(export_json, payload, config)
    return payload


# ---------------------------------------------------------------------------
# Live progress
# ---------------------------------------------------------------------------


@progress_operation("Master execution progress", operation_name="master_progress")
def run_master_progress(
    config: Config,
    db: Database,
    *,
    manifest_id: str = "",
    export_json: Optional[Path] = None,
) -> Dict[str, Any]:
    """Machine-readable status for every master journal, including stale-run detection."""
    from ..core.master_plan import (
        MASTER_PARENT_JOURNAL_KIND,
        MASTER_SHEETS_JOURNAL_KIND,
        journal_progress,
        load_journal,
    )

    kinds = (MASTER_PARENT_JOURNAL_KIND, MASTER_SHEETS_JOURNAL_KIND, "subgenre_move_execution")
    journals: List[Dict[str, Any]] = []
    if manifest_id:
        journal = load_journal(db, manifest_id)
        if journal:
            journals.append(journal)
    else:
        for name, _status, _updated in db.list_rollback_manifests():
            if any(str(name).startswith(kind) for kind in kinds):
                journal = load_journal(db, str(name))
                if journal:
                    journals.append(journal)
    report: Dict[str, Any] = {"schema": "musicvault.master_progress_report.v1", "runs": []}
    print("\n=== MASTER EXECUTION PROGRESS ===")
    if not journals:
        print("  No master execution journal found.")
    for journal in sorted(journals, key=lambda j: str(j.get("updated_utc") or ""), reverse=True):
        snapshot = journal_progress(journal)
        report["runs"].append(
            {
                "manifest_id": journal.get("manifest_id"),
                "kind": journal.get("kind"),
                "status": journal.get("status"),
                "plan_sha256": journal.get("plan_sha256"),
                **snapshot,
            }
        )
        print(f"\n  {journal.get('kind')}  {journal.get('manifest_id')}")
        print(f"    State:      {snapshot.get('activity')} ({snapshot.get('phase')})")
        print(f"    Operation:  {snapshot.get('operation')}")
        print(
            f"    Progress:   {snapshot.get('completed')}/{snapshot.get('total')} "
            f"(moved {snapshot.get('moved')}, held {snapshot.get('held')}, "
            f"failed {snapshot.get('failed')}, skipped {snapshot.get('skipped')})"
        )
        print(
            f"    Batch:      {snapshot.get('current_batch')}/{snapshot.get('batch_total')} "
            f"of ≤{snapshot.get('batch_size')}"
        )
        print(f"    Current:    {snapshot.get('current_item') or '—'} {snapshot.get('current_provider') or ''}".rstrip())
        print(
            f"    Timing:     elapsed={snapshot.get('elapsed_seconds')}s "
            f"rate={snapshot.get('throughput_per_minute')}/min eta={snapshot.get('eta_seconds')}s"
        )
        print(f"    Last good:  {snapshot.get('last_success_utc') or '—'}")
        print(f"    Resume:     {'yes' if snapshot.get('resume_available') else 'no'}")
        if snapshot.get("activity") == "stale":
            print("    [!] Stale record: not an active process. Resume to continue.")
        if snapshot.get("activity") == "blocked_network":
            print(f"    [!] Blocked: {snapshot.get('blocked_reason')}")
    _write_json(export_json, report, config)
    return report


# ---------------------------------------------------------------------------
# Evidence, key, tempo, HDRR, eligibility, completion
# ---------------------------------------------------------------------------


@progress_operation("Metadata recovery plan", operation_name="metadata_recovery_plan")
def run_evidence_recovery_plan(
    config: Config,
    db: Database,
    *,
    scope: str = "all",
    fields: Optional[Sequence[str]] = None,
    export_json: Optional[Path] = None,
) -> Dict[str, Any]:
    from ..core.evidence_recovery import build_recovery_plan

    _live_stage("evaluating stored evidence")
    plan = build_recovery_plan(
        db,
        config,
        scope=scope,
        fields=fields,
        progress_callback=_live_track_counter(),
    )
    counts = plan.get("counts") or {}
    print("\n=== CACHED EVIDENCE RECOVERY PLAN (READ-ONLY) ===")
    print(f"  Tracks evaluated:           {counts.get('tracks_evaluated', 0)}")
    print(f"  Tracks with recovery:       {counts.get('tracks_with_recovery', 0)}")
    print(f"  Recoverable fields:         {counts.get('recoverable_fields', 0)}")
    print(f"  By field:                   {plan.get('projected_recovered_fields')}")
    print(f"  Newly usable fields:        {plan.get('projected_newly_usable_fields')}")
    print(f"  Holds / Sheet proposals:    {counts.get('holds', 0)} / {counts.get('sheet_proposals', 0)}")
    if counts.get("excluded_bpm_measurements"):
        print(
            f"  Excluded measurements:      {counts['excluded_bpm_measurements']} "
            "(malformed stored BPM evidence; never used or invented)"
        )
    if counts.get("excluded_tracks"):
        print(
            f"  Excluded tracks:            {counts['excluded_tracks']} "
            "(stored evidence could not be evaluated; see the plan JSON errors)"
        )
    print(f"  Plan digest:                {plan.get('plan_sha256')}")
    print("  [!] Read-only: 0 provider calls, 0 Sheet/Drive writes, no cache deletion.")
    _write_json(export_json, plan, config)
    return plan


@progress_operation("Metadata recovery apply", operation_name="metadata_recovery_apply")
def run_evidence_recovery_apply(
    config: Config,
    db: Database,
    *,
    plan_path: Optional[Path],
    confirm_sha256: str,
    journal_path: Optional[Path] = None,
    export_json: Optional[Path] = None,
) -> Dict[str, Any]:
    from ..core.evidence_recovery import apply_recovery_plan

    if plan_path is None or not Path(plan_path).is_file():
        raise RuntimeError("metadata-recovery-apply requires an existing --plan JSON file.")
    plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    result = apply_recovery_plan(
        db,
        config,
        plan,
        str(confirm_sha256 or "").strip(),
        journal_path=journal_path,
    )
    print("\n=== CACHED EVIDENCE RECOVERY (LOCAL APPLY) ===")
    print(f"  Status:                     {result.get('status')}")
    print(f"  Recovered by field:         {result.get('recovered_by_field')}")
    print(f"  Previously unavailable:     {result.get('previously_unavailable_now_usable')}")
    print("  [!] Local metadata authority only; no Sheet, Drive, provider or research-state change.")
    _write_json(export_json, result, config)
    return result


@progress_operation("Key hold audit", operation_name="key_hold_audit")
def run_key_hold_audit(
    config: Config, db: Database, *, scope: str = "all", export_json: Optional[Path] = None
) -> Dict[str, Any]:
    from ..core.key_recovery_audit import classify_key_holds, key_hold_report_lines

    _live_stage("classifying key holds")
    report = classify_key_holds(
        db, config, scope=scope, progress_callback=_live_track_counter()
    )
    print("\n=== KEY HOLD AUDIT (READ-ONLY) ===")
    for line in key_hold_report_lines(report, limit=12):
        print(f"  {line}")
    _write_json(export_json, report, config)
    return report


@progress_operation("Key-only recovery", operation_name="key_only_recovery")
def run_key_only_recovery(
    config: Config,
    db: Database,
    *,
    scope: str = "all",
    apply: bool = False,
    approval_hash: str = "",
    journal_path: Optional[Path] = None,
    allow_local_apply: bool = False,
    export_json: Optional[Path] = None,
) -> Dict[str, Any]:
    from ..core.key_recovery_audit import apply_key_only_recovery, plan_key_only_recovery

    _live_stage("building the key-only plan")
    plan = plan_key_only_recovery(
        db, config, scope=scope, progress_callback=_live_track_counter()
    )
    summary = plan.get("summary") or {}
    reconciliation = plan.get("reconciliation") or {}
    print("\n=== TARGETED KEY-ONLY RECOVERY (READ-ONLY PLAN) ===")
    print(f"  Recoverable keys:           {summary.get('recoverable_keys', 0)}")
    print(f"  Cached evidence available:  {summary.get('cached_evidence_available', 0)}")
    print(
        "  Already verified / no change: "
        f"{summary.get('already_verified_no_change_required', 0)}"
    )
    print(
        "  Confidence/authority upgrade: "
        f"{summary.get('authority_upgrade_available', 0)}"
    )
    print(f"  Actual key correction:      {summary.get('actual_key_correction_available', 0)}")
    print(f"  Excluded candidates:        {summary.get('excluded_candidates', 0)}")
    for reason, count in (summary.get("excluded_candidate_reasons") or {}).items():
        print(f"    excluded ({reason}): {count}")
    print(f"  Hold categories:            {summary.get('counts_by_category')}")
    print(f"  Recovery kinds:             {summary.get('counts_by_recovery_kind')}")
    print(f"  Requires re-analysis:       {summary.get('requires_targeted_reanalysis', 0)}")
    print(f"  Reconciled by file ID:      {reconciliation.get('reconciled')}")
    print(f"  BPM values touched:         0")
    print(f"  Plan digest:                {plan.get('plan_sha256')}")
    payload: Dict[str, Any] = plan
    if apply:
        _live_stage("applying approved keys")
        result = apply_key_only_recovery(
            db,
            config,
            plan,
            str(approval_hash or "").strip(),
            journal_path=journal_path,
            allow_local_apply=allow_local_apply,
            progress_callback=_live_track_counter(),
        )
        payload = {"plan": plan, "apply": result}
        print("\n=== KEY-ONLY RECOVERY (APPLY) ===")
        print(f"  Status:                     {result.get('status')}")
        print(f"  Keys written:               {result.get('keys_written', result.get('applied', 0))}")
        print(f"  BPM values preserved:       {result.get('bpm_values_preserved', 0)}")
    else:
        print("  [!] Preview only; approve the digest to apply.")
    _write_json(export_json, payload, config)
    return payload


@progress_operation("Tempo audit", operation_name="tempo_audit")
def run_tempo_audit(
    config: Config,
    db: Database,
    *,
    scope: str = "all",
    sample_limit: int = 500,
    export_json: Optional[Path] = None,
) -> Dict[str, Any]:
    from ..core.tempo_audit import audit_bpm_evidence, tempo_audit_lines

    report = audit_bpm_evidence(db, config, scope=scope, sample_limit=sample_limit)
    print("\n=== ACOUSTIC BPM ACCURACY AUDIT (READ-ONLY) ===")
    for line in tempo_audit_lines(report, limit=15):
        print(f"  {line}")
    _write_json(export_json, report, config)
    return report


@progress_operation("HDRR policy audit", operation_name="hdrr_audit")
def run_hdrr_policy_audit(
    config: Config,
    db: Database,
    *,
    export_json: Optional[Path] = None,
) -> Dict[str, Any]:
    from ..core.hdrr_audit import (
        explain_hdrr_field_policy,
        hdrr_example_investigations,
        hdrr_policy_diagnostics,
    )

    report = explain_hdrr_field_policy(db, config)
    examples = hdrr_example_investigations(db, config)
    diagnostics = hdrr_policy_diagnostics(report)
    summary = report.get("summary") or {}
    print("\n=== HDRR POLICY AND PROVENANCE AUDIT (READ-ONLY) ===")
    print(f"  HDRR candidates audited:    {summary.get('hdrr_candidates_audited', 0)}")
    print(f"  Provenance:                 {summary.get('provenance_counts')}")
    print(f"  Licensing by field:         {summary.get('licensing_counts_by_field')}")
    print(f"  Self-corroboration flags:   {summary.get('self_corroboration_candidates', 0)}")
    print(f"  Conflicts / manual:         {summary.get('conflict_candidates', 0)} / {summary.get('manual_override_candidates', 0)}")
    for example in examples:
        label = f"{example.get('artist') or ''} — {example.get('title') or example.get('name') or ''}".strip(" —")
        print(f"    {label or example.get('file_id')}: {example.get('status') or example.get('summary') or ''}")
    if diagnostics.get("inconsistencies"):
        print(f"  [!] Policy inconsistencies: {len(diagnostics['inconsistencies'])}")
    print("  [i] Licensing eligibility and metadata confidence are reported separately.")
    _write_json(export_json, {"report": report, "examples": examples, "diagnostics": diagnostics}, config)
    return {"report": report, "examples": examples, "diagnostics": diagnostics}


def _eligibility_records(config: Config, db: Database, scope: str) -> List[Dict[str, Any]]:
    from ..core.artist_rules import load_artist_rules
    from ..core.coverage import _disabled_families
    from ..core.routing import assess_route, candidate_exclusions
    from ..core.rules import hdrr_policy_from_config
    from ..core.validation import DEFAULT_MAX_ATTEMPTS, research_state
    from ..core.library_scope import normalize_scope, scope_roles
    from ..core.master_plan import utc_iso as _utc_iso

    canonical_scope = normalize_scope(scope)
    tracks = db.get_all_tracks(live_only=False)
    if canonical_scope != "all":
        # Membership is authoritative when the table exists; fall back to the legacy flags.
        roles = scope_roles(canonical_scope)
        tracked = {t.file_id for t in tracks if (t.is_live_source and "source" in roles) or ((not t.is_live_source) and "destination" in roles)}
        tracks = [t for t in tracks if t.file_id in tracked]
    artist_rules = load_artist_rules(db=db, config=config, active_only=True)
    hdrr_policy = hdrr_policy_from_config(config)
    disabled = _disabled_families(config)
    records: List[Dict[str, Any]] = []
    now = _utc_iso()
    for track in tracks:
        if track.quarantined or track.content_stale:
            continue
        candidates = db.get_candidates(track.file_id)
        state, reason = research_state(track, now_iso=now, max_attempts=DEFAULT_MAX_ATTEMPTS)
        common = dict(
            disabled_families=disabled,
            artist_rules=artist_rules,
            hdrr_policy=hdrr_policy,
            research_state=state,
            research_reason=reason,
            parents=[],
            vault_folders=None,
        )
        legacy = assess_route(track, candidates, field_level_eligibility=False, **common)
        field_level = assess_route(track, candidates, field_level_eligibility=True, **common)
        records.append(
            {
                "file_id": track.file_id,
                "name": track.name,
                "default": legacy["parent_route"],
                "field_level": (field_level.get("research") or {}).get("field_level_detail") or field_level["parent_route"],
                "before_reason": legacy["parent_route"]["reason"],
                "after_reason": field_level["parent_route"]["reason"],
            }
        )
    return records


@progress_operation("Eligibility comparison", operation_name="eligibility")
def run_eligibility_comparison(
    config: Config,
    db: Database,
    *,
    scope: str = "all",
    export_json: Optional[Path] = None,
) -> Dict[str, Any]:
    """Investigate how many research-not-terminal holds are unrelated to parent-genre evidence."""
    from ..core.eligibility import compare_parent_eligibility, exclusion_attribution

    records = _eligibility_records(config, db, scope)
    comparison = compare_parent_eligibility(records, field_level=True)
    attribution = exclusion_attribution(records)
    print("\n=== PARENT ROUTING ELIGIBILITY: BEFORE / AFTER (READ-ONLY) ===")
    print(f"  Tracks evaluated:           {comparison.get('total')}")
    print(f"  Legacy eligible / held:     {comparison['before']['eligible']} / {comparison['before']['held']}")
    print(f"  Field-level eligible / held:{comparison['after']['eligible']:>4} / {comparison['after']['held']}")
    print(f"  Newly eligible:             {comparison.get('newly_eligible')}")
    print(f"  Still held:                 {comparison.get('still_held')}")
    print(f"  Regressed:                  {comparison.get('regressed')}")
    print("  Legacy hold attribution:")
    for reason, number in sorted(comparison["before"]["attribution"].items(), key=lambda kv: -kv[1])[:10]:
        print(f"    {reason}: {number}")
    print("  Field-level primary attribution:")
    for reason, number in sorted(attribution.get("primary", {}).items(), key=lambda kv: -kv[1])[:10]:
        print(f"    {reason}: {number}")
    print("  [i] Owner-approval and identity/conflict safeguards are unchanged.")
    payload = {"comparison": comparison, "attribution": attribution}
    _write_json(export_json, payload, config)
    return payload


@progress_operation("Completion dashboard", operation_name="completion")
def run_completion_dashboard(
    config: Config,
    db: Database,
    *,
    scope: str = "all",
    export_json: Optional[Path] = None,
    export_csv: Optional[Path] = None,
) -> Dict[str, Any]:
    from ..core.completion import (
        build_completion_report,
        completion_summary_lines,
        write_completion_exports,
    )

    report = build_completion_report(db, config, scope=scope)
    print("\n=== UNIFIED LIBRARY COMPLETION DASHBOARD ===")
    for line in completion_summary_lines(report):
        print(f"  {line}")
    written = write_completion_exports(report, json_path=export_json, csv_path=export_csv)
    if written.get("json"):
        print(f"[✓] JSON report written to {written['json']}")
    if written.get("csv"):
        print(f"[✓] CSV report written to {written['csv']} ({written.get('rows')} rows)")
    return report


# ---------------------------------------------------------------------------
# Manual subgenre workflow (requirement 12)
# ---------------------------------------------------------------------------


def run_subgenre_dropdown(
    config: Config,
    db: Database,
    *,
    controlled_sheets_override: Optional[Any] = None,
    sheets_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """Install the editable User Subgenre dropdown on the Tracks tab."""
    from ..core.subgenre_workflow import build_editable_subgenre_dropdown
    from ..core.subgenre_sync import resolve_sync_columns

    read_sheets = _resolve_sheets(config, sheets_override)
    if read_sheets is None:
        raise RuntimeError("Google authentication is required to read the Tracks sheet.")
    header = read_sheets.fetch_header_row(config.sheet_id, "Tracks!1:1")
    columns = resolve_sync_columns(header)
    col = columns.get("user_subgenre_col")
    if col is None:
        raise RuntimeError(
            "The Tracks sheet has no 'User Subgenre' column. Run the Tracks column setup first."
        )
    meta = read_sheets.get_spreadsheet_metadata(config.sheet_id)
    tab_id = None
    for sheet in meta.get("sheets") or []:
        if str((sheet.get("properties") or {}).get("title") or "") == "Tracks":
            tab_id = int((sheet.get("properties") or {}).get("sheetId") or 0)
    body = build_editable_subgenre_dropdown(
        existing=[], sheet_id=int(tab_id or 0), column_index=int(col)
    )
    controlled = _resolve_controlled_sheets(config, controlled_sheets_override)
    controlled.batch_update(config.sheet_id, body["requests"])
    print("\n=== EDITABLE SUBGENRE DROPDOWN ===")
    print(f"  Column:                     {col + 1}")
    print(f"  Values:                     {len(body['allowed_values'])} (editable, strict=False)")
    print(f"  Rejected unsafe values:     {len(body.get('rejected_values') or [])}")
    print("[✓] Dropdown applied. Select or type a subgenre, then run the subgenre sync.")
    return body


@progress_operation("Subgenre plan", operation_name="subgenre_plan")
def run_subgenre_plan(
    config: Config,
    db: Database,
    *,
    scope: str = "all",
    max_items: Optional[int] = None,
    export_json: Optional[Path] = None,
    drive_override: Optional[Any] = None,
    sheets_override: Optional[Any] = None,
) -> Dict[str, Any]:
    from ..core.subgenre_workflow import build_subgenre_move_plan, summarize_subgenre_plan

    drive = _resolve_drive(config, drive_override)
    if drive is None:
        return {"mode": "error", "error": "authentication_required"}
    sheets = _resolve_sheets(config, sheets_override)
    if sheets is None:
        raise RuntimeError(
            "Google authentication is required to read the Tracks sheet; a subgenre plan never "
            "assumes manual intent from an unread Sheet."
        )
    plan = build_subgenre_move_plan(
        config, db, drive, scope=scope, max_items=max_items, sheets=sheets
    )
    summary = summarize_subgenre_plan(plan)
    counts = summary["counts"]
    print("\n=== SUBGENRE ORGANISATION PLAN (READ-ONLY) ===")
    print(f"  Items / already correct:    {counts.get('items', 0)} / {counts.get('already_correct', 0)}")
    print(f"  Missing folders proposed:   {len(summary['proposed_folders'])}")
    print(f"  Holds:                      {counts.get('holds', 0)}")
    print("  Holds by reason:")
    for reason, number in sorted(summary["holds_by_reason"].items(), key=lambda kv: -kv[1])[:10]:
        print(f"    {reason}: {number}")
    for item in summary["items"][:10]:
        print(f"    {_mask(item['file_id'])}: {item['genre']}/{item['user_subgenre']} → {item['destination_path']} ({item['action']})")
    print(f"  Plan digest:                {summary['plan_sha256']}")
    print("  [!] Preview only. User Subgenre drives movement; machine suggestions never do.")
    _write_json(export_json, plan, config)
    return plan


@progress_operation("Subgenre execution", operation_name="subgenre_execute")
def run_subgenre_execute(
    config: Config,
    db: Database,
    *,
    plan_path: Optional[Path],
    confirm_sha256: str,
    approve_file_ids: Optional[Sequence[str]] = None,
    approve_folder_keys: Optional[Sequence[str]] = None,
    journal_path: Optional[Path] = None,
    batch_size: int = 25,
    drive_override: Optional[Any] = None,
    sheets_override: Optional[Any] = None,
) -> Dict[str, Any]:
    from ..core.subgenre_workflow import execute_subgenre_move_plan

    if plan_path is None or not Path(plan_path).is_file():
        raise RuntimeError("subgenre-execute requires an existing --plan JSON file.")
    if journal_path is None:
        raise RuntimeError("subgenre-execute requires --journal.")
    plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    drive = _resolve_drive(config, drive_override)
    if drive is None:
        return {"mode": "error", "error": "authentication_required"}
    sheets = _resolve_sheets(config, sheets_override)
    if sheets is None:
        raise RuntimeError("Google authentication is required to re-read the Tracks sheet.")
    result = execute_subgenre_move_plan(
        config,
        db,
        drive,
        plan,
        str(confirm_sha256 or "").strip(),
        approve_file_ids=list(approve_file_ids) if approve_file_ids else None,
        approve_folder_keys=list(approve_folder_keys) if approve_folder_keys else None,
        journal_path=Path(journal_path),
        batch_size=int(batch_size),
        sheets=sheets,
    )
    print("\n=== SUBGENRE ORGANISATION EXECUTION ===")
    print(f"  Journal / status:           {result.get('manifest_id')} / {result.get('status')}")
    counts = result.get("counts") or {}
    for key in ("moved", "already_correct", "created_folder_then_moved", "held_recheck", "failed", "unknown_needs_reconcile"):
        if key in counts:
            print(f"  {key:<28}{counts.get(key)}")
    if result.get("needs_reconcile"):
        print("  [!] Unknown outcomes are never retried; reconcile from the journal.")
    return result


@progress_operation("Subgenre rollback", operation_name="subgenre_rollback")
def run_subgenre_rollback(
    config: Config,
    db: Database,
    *,
    manifest_id: str,
    confirm_sha256: str = "",
    journal_path: Optional[Path] = None,
    drive_override: Optional[Any] = None,
) -> Dict[str, Any]:
    from ..core.subgenre_workflow import (
        build_subgenre_rollback_plan,
        execute_subgenre_rollback_plan,
    )

    plan = build_subgenre_rollback_plan(db, str(manifest_id or ""))
    print("\n=== SUBGENRE ROLLBACK (PREVIEW) ===")
    print(f"  Items:                      {len(plan.get('items') or [])}")
    print(f"  Digest:                     {plan.get('plan_sha256')}")
    if str(confirm_sha256 or "").strip():
        drive = _resolve_drive(config, drive_override)
        if drive is None:
            raise RuntimeError("Google authentication is required to execute a rollback.")
        result = execute_subgenre_rollback_plan(
            config,
            db,
            drive,
            plan,
            str(confirm_sha256).strip(),
            journal_path=journal_path,
        )
        print(f"  Status:                     {result.get('status')}")
        return {"plan": plan, "apply": result}
    print("  [!] Preview only. Pass --confirm-sha256 to execute exactly this digest.")
    return plan
