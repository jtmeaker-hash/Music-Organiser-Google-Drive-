"""Interactive MusicVault menu (v2.2.3 whole-library workbench).

Every primary production workflow is reachable from this menu, grouped by the task the operator is
doing, so nobody has to copy long Python commands. The safety contract is unchanged: previews are
read-only, a live mutation needs the exact approval digest plus a journal, and no option launches an
unrequested scan, provider call or write.

Numbering is backwards compatible: options 1-26 keep the meaning they had in v2.2.2.1 (the menu
dispatch contract is pinned by regression tests), and every v2.2.3 workflow is added at 27-44.
Long output is formatted for narrow Termux screens.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .. import __version__
from ..config import Config
from ..db import Database
from ..termux import detect_environment
from .commands import (
    run_backup,
    run_benchmark,
    run_hydrate,
    run_inventory_reconcile,
    run_key_override,
    run_key_recovery,
    run_key_sync,
    run_library_audit,
    run_manual_classify,
    run_manual_subgenre_confirmation,
    run_metadata_report,
    run_parent_route_batch_execute,
    run_parent_route_batch_plan,
    run_preview,
    run_providers,
    run_reliability,
    run_research,
    run_scan,
    run_sheet_setup,
    run_status,
    run_suggestion_sync,
    run_vault_folder_execute,
    run_vault_folder_plan,
)
from .formatting import get_terminal_width
from .v223 import (
    run_completion_dashboard,
    run_eligibility_comparison,
    run_guided_advancement,
    run_key_provenance_audit,
    run_parent_routing_audit,
    run_suggested_subgenre,
    run_evidence_recovery_apply,
    run_evidence_recovery_plan,
    run_hdrr_policy_audit,
    run_key_hold_audit,
    run_key_only_recovery,
    run_master_parent_execute,
    run_master_parent_plan,
    run_master_parent_reconcile,
    run_master_parent_rollback,
    run_master_progress,
    run_master_sheet_execute,
    run_master_sheet_plan,
    run_master_sheet_rollback,
    run_subgenre_dropdown,
    run_subgenre_execute,
    run_subgenre_plan,
    run_subgenre_rollback,
    run_tempo_audit,
)
from .v225 import (
    run_acoustic_modes,
    run_authority_report,
    run_bpm_type_audit,
    run_catalogue_authority,
    run_export_status,
    run_genre_quality,
    run_guided_workflow,
    run_hdrr_authority,
    run_parent_plan,
    run_research_plan,
    run_sheet_batches,
    run_sheet_field_plan,
    run_trust_benchmark,
    run_work_report,
)
from .ai_verify import run_ai_status, run_ai_verify
from .serper import run_serper_research, run_serper_status
from .legacy_review import (
    run_legacy_audit,
    run_legacy_reconcile_preview,
    run_legacy_review,
)
from .wizard import run_setup_wizard

PARENT_PLAN_FILE = "master_parent_plan_223.json"
PARENT_JOURNAL_FILE = "master_parent_journal_223.jsonl"
SHEET_PLAN_FILE = "master_sheets_plan_223.json"
SHEET_JOURNAL_FILE = "master_sheets_journal_223.jsonl"
RECOVERY_PLAN_FILE = "metadata_recovery_plan_223.json"
SUBGENRE_PLAN_FILE = "subgenre_plan_223.json"
SUBGENRE_JOURNAL_FILE = "subgenre_journal_223.jsonl"


def _pause() -> None:
    input("\nPress ENTER to return to the menu...")


def _ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    raw = input(f"{prompt}{suffix}: ").strip()
    return raw or default


def _confirm(prompt: str) -> bool:
    return _ask(f"{prompt} (yes/no)", "no").strip().lower() in ("yes", "y")


def _yes(prompt: str) -> bool:
    return _ask(f"{prompt} (yes/no)", "yes").strip().lower() in ("yes", "y")


def _int_or_none(value: str) -> Any:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        print(f"[!] '{text}' is not a number; the default will be used.")
        return None


def _safe(label: str, fn: Any, config: Config) -> None:
    try:
        fn()
    except Exception as exc:  # a menu action must never take the whole session down
        print(f"[!] {label} failed: {config.redact(exc)}")


def _pipeline(config: Config, db: Database) -> None:
    """Bounded, resumable full-library pass: scan, hydrate, research, preview."""
    if not _confirm("Run the bounded full-library pass (scan, hydrate, research, preview)"):
        from ..core.live_progress import operation

        with operation(config, "Full library pass", operation_name="pipeline") as progress:
            progress.cancel("operator declined before any work")
        print("[i] Cancelled. Nothing was run.")
        return
    run_scan(config, db)
    run_hydrate(config, db, limit=10, max_mib=32.0, allow_full_download=False)
    run_research(config, db, limit=10)
    run_preview(config, db, limit=25)
    print("\n[i] Stage checkpoints are preserved; choose this option again to resume.")


def _key_recovery_apply(config: Config, db: Database) -> None:
    plan = run_key_recovery(config, db, scope="all")
    print("\n[i] Review the plan above before approving.")
    approval = _ask("Preview hash to approve (blank cancels)")
    if not approval:
        print("[i] Cancelled; nothing was written.")
        return
    journal = _ask("Journal path", "musicvault_key_recovery.jsonl")
    run_key_recovery(
        config,
        db,
        scope="all",
        apply=True,
        approval_hash=approval,
        journal=Path(journal),
    )


def _key_override(config: Config, db: Database) -> None:
    action = _ask("Action: list / set / clear", "list").lower()
    if action == "set":
        file_id = _ask("Exact Drive file ID")
        key = _ask("Camelot key (1A..12B)")
        note = _ask("Note", "manual")
        if file_id and key:
            run_key_override(config, db, file_id=file_id, key=key, note=note)
        else:
            print("[!] Both a file ID and a key are required.")
    elif action == "clear":
        file_id = _ask("Exact Drive file ID")
        if file_id:
            run_key_override(config, db, file_id=file_id, clear=True)
    else:
        run_key_override(config, db, list_all=True)


def _key_sync(config: Config, db: Database) -> None:
    plan = run_key_sync(config, db)
    print("\n[i] Preview only. To lock the selections:")
    approval = _ask("Preview hash (blank keeps preview only)")
    if not approval:
        return
    journal = _ask("Journal path", "musicvault_key_sync.jsonl")
    run_key_sync(config, db, apply=True, approval_hash=approval, journal=Path(journal))


def _folder_plan(config: Config, db: Database) -> None:
    plan = run_vault_folder_plan(config, db, scope="all")
    export = _ask("Save this plan to a JSON file", "vault_folder_plan.json")
    if export:
        from .formatting import export_safe_json

        export_safe_json(Path(export), plan, config.known_secrets())
        print(f"[✓] Plan written to {export}")


def _folder_execute(config: Config, db: Database) -> None:
    import json

    plan_path = _ask("Folder plan JSON path")
    if not plan_path:
        print("[!] A plan file is required.")
        return
    try:
        plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[!] Could not read the plan: {config.redact(exc)}")
        return
    digest = str(plan.get("preview_hash") or "")
    keys = [str(i.get("folder_key") or "") for i in plan.get("items") or [] if i.get("status") == "create_on_apply"]
    print(f"  Planned folders to create: {len(keys)}")
    for item in [i for i in plan.get("items") or [] if i.get("status") == "create_on_apply"][:20]:
        print(f"    {item.get('path')}")
    journal = _ask("Journal path", "musicvault_folder_creation.jsonl")
    if not digest or not keys or not journal:
        print("[!] The plan has no missing folders, no digest, or no journal; nothing to do.")
        return
    if not _confirm("Create exactly these folders now"):
        print("[i] Cancelled; nothing was created.")
        return
    run_vault_folder_execute(
        config,
        db,
        plan_path=Path(plan_path),
        confirm_sha256=digest,
        approve_folder_keys=keys,
        journal=Path(journal),
    )


# ---------------------------------------------------------------------------
# Parent organisation (master workflow; options 24, 25, 38 and 39)
# ---------------------------------------------------------------------------


def _parent_route_preview(config: Config, db: Database) -> None:
    """Whole-library master parent plan (pilot / custom / all eligible)."""
    mode = _ask("Mode: pilot / custom / all", "pilot").lower()
    limit = None
    if mode in ("pilot", "custom"):
        limit = _int_or_none(_ask("Item limit (blank = 10 for pilot, all for custom)", "10" if mode == "pilot" else ""))
    scope = _ask("Scope: all / source / vault", "all").lower()
    field_level = _yes("Use field-level eligibility (allow parent routing when only BPM/key/subgenre are incomplete)")
    export = _ask("Save this master plan to", PARENT_PLAN_FILE)
    plan = run_master_parent_plan(
        config,
        db,
        mode=mode,
        limit=limit,
        scope=scope,
        field_level=field_level,
        export_json=Path(export) if export else None,
    )
    if plan.get("mode") == "error":
        return
    print("  [i] One approval covers this whole plan; execution runs in automatic ≤25-file batches.")


def _parent_route_execute(config: Config, db: Database) -> None:
    """Execute an approved parent plan: master engine, or the legacy bounded batch."""
    import json

    plan_path = _ask("Parent route plan JSON path")
    if not plan_path:
        print("[!] A plan file is required.")
        return
    try:
        plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[!] Could not read the plan: {config.redact(exc)}")
        return
    digest = str(plan.get("plan_sha256") or "")

    if str(plan.get("execution_mode") or "") == "master":
        items = plan.get("items") or []
        folders = plan.get("proposed_folders") or []
        print(f"  Master plan items:          {len(items)}")
        print(f"  Missing folders proposed:   {len(folders)}")
        for item in items[:20]:
            print(
                f"    {item.get('name')} -> "
                f"{item.get('destination_name') or item.get('destination_parent_id')}"
            )
        for folder in folders[:20]:
            print(f"    folder to create: {folder.get('path')} ({len(folder.get('file_ids') or [])} file(s))")
        approve_folders = []
        if folders and _confirm("Approve creating exactly these missing folders"):
            approve_folders = [str(f.get("folder_key") or "") for f in folders]
        journal = _ask("Execution journal path", PARENT_JOURNAL_FILE)
        if not digest or not journal:
            print("[!] The plan has no digest or no journal; nothing to do.")
            return
        if not (items or approve_folders):
            print("[i] Nothing approved to execute.")
            return
        if not _confirm(f"Execute exactly this approved plan ({len(items)} move(s)) in ≤25-file batches now"):
            print("[i] Cancelled; nothing was moved.")
            return
        run_master_parent_execute(
            config,
            db,
            plan_path=Path(plan_path),
            confirm_sha256=digest,
            approve_folder_keys=approve_folders or None,
            journal_path=Path(journal),
        )
        return

    # Legacy bounded single-batch plan (unchanged behaviour and keyword contract).
    ids = [str(i.get("file_id") or "") for i in plan.get("items") or []]
    print(f"  Approved items: {len(ids)}")
    for item in (plan.get("items") or [])[:20]:
        print(f"    {item.get('name')} -> {item.get('destination_name') or item.get('destination_parent_id')}")
    journal = _ask("Journal path", "musicvault_parent_route_222.jsonl")
    if not digest or not ids or not journal:
        print("[!] The plan has no items, no digest, or no journal; nothing to do.")
        return
    if not _confirm("Move exactly these files to their approved parents now"):
        print("[i] Cancelled; nothing was moved.")
        return
    run_parent_route_batch_execute(
        config,
        db,
        plan_path=Path(plan_path),
        confirm_sha256=digest,
        approve_file_ids=ids,
        journal_path=Path(journal),
    )


def _parent_reconcile(config: Config, db: Database) -> None:
    """Resume an interrupted master execution, or reconcile its unresolved read-backs."""
    manifest = _ask("Master parent journal manifest ID (blank = list is in option 44)")
    if not manifest:
        print("[i] Nothing selected.")
        return
    run_master_parent_reconcile(
        config,
        db,
        manifest_id=manifest,
        journal_path=Path(_ask("Reconcile report journal", "master_parent_reconcile_223.jsonl")),
    )
    print("  [i] To resume remaining work, re-run option 25 with the same approved plan.")


def _parent_rollback(config: Config, db: Database) -> None:
    manifest = _ask("Master parent journal manifest ID")
    if not manifest:
        return
    preview = run_master_parent_rollback(config, db, manifest_id=manifest)
    if not preview.get("items"):
        return
    if not _confirm("Roll back exactly these confirmed movements"):
        print("[i] Cancelled; nothing was restored.")
        return
    run_master_parent_rollback(
        config,
        db,
        manifest_id=manifest,
        confirm_sha256=str(preview.get("plan_sha256") or ""),
        journal_path=Path(_ask("Rollback journal", "master_parent_rollback_223.jsonl")),
    )


# ---------------------------------------------------------------------------
# Sheets and metadata (master workflow; options 27-37)
# ---------------------------------------------------------------------------


def _master_sheet_plan(config: Config, db: Database) -> None:
    fields = _ask("Fields: all / bpm / key / parent_genre / subgenre / combination", "all")
    export = _ask("Save this master preview to", SHEET_PLAN_FILE)
    plan = run_master_sheet_plan(
        config,
        db,
        fields=fields,
        export_json=Path(export) if export else None,
    )
    if plan.get("mode") == "error":
        return
    print("  [i] One approval covers every row; execution writes automatic internal batches of ≤50 rows.")


def _master_sheet_execute(config: Config, db: Database) -> None:
    plan_path = _ask("Master Sheet plan JSON path", SHEET_PLAN_FILE)
    if not plan_path:
        return
    import json

    try:
        plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[!] Could not read the plan: {config.redact(exc)}")
        return
    print(f"  Rows approved:              {plan.get('row_count')}")
    print(f"  Metadata fields / cells:    {plan.get('metadata_field_writes')} / {plan.get('cell_count')}")
    print(f"  Master digest:              {plan.get('plan_sha256')}")
    if not _confirm("Write exactly these approved rows in ≤50-row batches now"):
        print("[i] Cancelled; nothing was written.")
        return
    journal = _ask("Execution journal path", SHEET_JOURNAL_FILE)
    run_master_sheet_execute(
        config,
        db,
        plan_path=Path(plan_path),
        confirm_sha256=str(plan.get("plan_sha256") or ""),
        journal_path=Path(journal),
    )


def _master_sheet_rollback(config: Config, db: Database) -> None:
    manifest = _ask("Master Sheet journal manifest ID")
    if not manifest:
        return
    preview = run_master_sheet_rollback(config, db, manifest_id=manifest)
    if not preview.get("tasks"):
        return
    if not _confirm("Restore exactly the pre-write cells of these batches"):
        print("[i] Cancelled; nothing was restored.")
        return
    run_master_sheet_rollback(
        config,
        db,
        manifest_id=manifest,
        confirm_sha256=str(preview.get("plan_sha256") or ""),
    )


def _recovery_plan(config: Config, db: Database) -> None:
    scope = _ask("Scope: all / source / vault", "all").lower()
    export = _ask("Save this recovery plan to", RECOVERY_PLAN_FILE)
    run_evidence_recovery_plan(
        config,
        db,
        scope=scope,
        export_json=Path(export) if export else None,
    )


def _recovery_apply(config: Config, db: Database) -> None:
    plan_path = _ask("Recovery plan JSON path", RECOVERY_PLAN_FILE)
    if not plan_path:
        return
    import json

    try:
        plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[!] Could not read the plan: {config.redact(exc)}")
        return
    if not _confirm("Apply these cached-evidence values to the local metadata authority"):
        print("[i] Cancelled; nothing was written.")
        return
    run_evidence_recovery_apply(
        config,
        db,
        plan_path=Path(plan_path),
        confirm_sha256=str(plan.get("plan_sha256") or ""),
        journal_path=Path(_ask("Recovery journal", "metadata_recovery_journal_223.jsonl")),
    )


def _key_hold_audit(config: Config, db: Database) -> None:
    run_key_hold_audit(config, db, scope=_ask("Scope: all / source / vault", "all").lower())


def _key_only_recovery(config: Config, db: Database) -> None:
    scope = _ask("Scope: all / source / vault", "all").lower()
    plan = run_key_only_recovery(config, db, scope=scope)
    print("  [i] Preview only. Targeted key recovery never touches a validated BPM.")
    if not plan.get("items"):
        return
    if not _confirm("Apply exactly these recovered keys to the local metadata authority"):
        print("[i] Cancelled; nothing was written.")
        return
    run_key_only_recovery(
        config,
        db,
        scope=scope,
        apply=True,
        approval_hash=str(plan.get("plan_sha256") or ""),
        journal_path=Path(_ask("Key recovery journal", "key_only_recovery_223.jsonl")),
        allow_local_apply=True,
    )


def _progress(config: Config) -> None:
    """Live progress monitor: active operations first, then the persisted engine snapshot."""
    from ..core.live_progress import read_live_operations
    from ..db import Database as _Database
    from .progress_report import run_progress

    live = read_live_operations(config)
    active = int(live.get("active") or 0)
    watch = False
    if active:
        watch = _confirm(
            f"{active} active operation(s): watch live until they finish (Ctrl+C to stop)"
        )
    run_progress(
        config,
        _Database(config.db_path, initialize=False, read_only=True),
        once=not watch,
        watch=watch,
        interval=2.0,
        width=0,
        export_json=None,
        live=True,
        stop_when_idle=True,
    )
    if not watch:
        print("\n[i] A second terminal can follow this live: musicvault progress --live --watch")


def _master_progress(config: Config, db: Database) -> None:
    from ..core.live_progress import read_live_operations, render_live_operations

    print(render_live_operations(read_live_operations(config)))
    print()
    export = _ask("Export machine-readable progress JSON (blank = screen only)")
    run_master_progress(
        config,
        db,
        manifest_id=_ask("Journal manifest ID (blank = all master runs)"),
        export_json=Path(export) if export else None,
    )


def _manual_subgenre_confirm(config: Config, db: Database) -> None:
    raw = _ask("Exact Drive file IDs, comma-separated")
    subgenre = _ask("Confirmed subgenre (e.g. Frenchcore / Hybrid)")
    if not raw or not subgenre:
        print("[!] Both the file IDs and the subgenre are required.")
        return
    file_ids = [f.strip() for f in raw.split(",") if f.strip()]
    preview = run_manual_subgenre_confirmation(config, db, file_ids=file_ids, subgenre=subgenre)
    if not preview.get("changes"):
        print("[i] Nothing to confirm; see the holds above.")
        return
    if not _confirm("Lock exactly the subgenre changes shown above"):
        print("[i] Cancelled; nothing was written.")
        return
    journal = _ask("Journal path", "musicvault_manual_subgenre_222.jsonl")
    run_manual_subgenre_confirmation(
        config,
        db,
        file_ids=file_ids,
        subgenre=subgenre,
        apply=True,
        approval_hash=str(preview.get("preview_hash") or ""),
        journal_path=Path(journal) if journal else None,
    )


def _subgenre_plan(config: Config, db: Database) -> None:
    plan = run_subgenre_plan(
        config,
        db,
        scope=_ask("Scope: all / source / vault", "all").lower(),
        max_items=_int_or_none(_ask("Maximum movements (blank = all eligible)")),
        export_json=Path(_ask("Save this plan to", SUBGENRE_PLAN_FILE)),
    )
    if plan.get("mode") == "error":
        return
    print("  [i] User Subgenre drives movement; machine suggestions never do.")


def _subgenre_execute(config: Config, db: Database) -> None:
    import json

    plan_path = _ask("Subgenre plan JSON path", SUBGENRE_PLAN_FILE)
    if not plan_path:
        return
    try:
        plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[!] Could not read the plan: {config.redact(exc)}")
        return
    folders = plan.get("proposed_folders") or []
    for folder in folders[:20]:
        print(f"    folder to create: {folder.get('path')}")
    approve_folders = []
    if folders and _confirm("Approve creating exactly these subgenre folders"):
        approve_folders = [str(f.get("folder_key") or "") for f in folders]
    if not _confirm("Move exactly these tracks to their approved subgenre folders"):
        print("[i] Cancelled; nothing was moved.")
        return
    run_subgenre_execute(
        config,
        db,
        plan_path=Path(plan_path),
        confirm_sha256=str(plan.get("plan_sha256") or ""),
        approve_folder_keys=approve_folders or None,
        journal_path=Path(_ask("Execution journal", SUBGENRE_JOURNAL_FILE)),
    )


def _subgenre_rollback(config: Config, db: Database) -> None:
    manifest = _ask("Subgenre journal manifest ID")
    if not manifest:
        return
    preview = run_subgenre_rollback(config, db, manifest_id=manifest)
    if not preview.get("items"):
        return
    if not _confirm("Roll back exactly these confirmed subgenre movements"):
        print("[i] Cancelled; nothing was restored.")
        return
    run_subgenre_rollback(
        config,
        db,
        manifest_id=manifest,
        confirm_sha256=str(preview.get("plan_sha256") or ""),
        journal_path=Path(_ask("Rollback journal", "subgenre_rollback_223.jsonl")),
    )


def _subgenre_dropdown(config: Config, db: Database) -> None:
    run_subgenre_dropdown(config, db)
    print("  [i] Select or type a subgenre in the Tracks sheet, then run option 40.")


def _guided_advance(config: Config, db: Database) -> None:
    """Assess, show the safe cached recoveries, then apply only an approved digest."""
    scope = _ask("Scope: all / source / vault", "all").lower()
    plan = run_guided_advancement(config, db, scope=scope)
    digest = str((plan or {}).get("safe_plan_sha256") or "")
    safe_items = len(((plan or {}).get("safe_recovery_plan") or {}).get("items") or [])
    if not digest or not safe_items:
        print("  [i] Nothing is safe to persist from cached evidence right now.")
        return
    if not _confirm(
        f"Persist cached evidence for exactly these {safe_items} track(s) from this digest"
    ):
        print("  [i] Cancelled; nothing was written.")
        return
    run_guided_advancement(
        config,
        db,
        scope=scope,
        apply=True,
        approval=digest,
        journal_path=Path(_ask("Journal path", "guided_advance_224.jsonl")),
        checkpoint_path=Path(_ask("Checkpoint path", "guided_advance_224.checkpoint.json")),
        export_json=Path(_ask("JSON report path", "guided_advance_224.json")),
    )


def _key_provenance(config: Config, db: Database) -> None:
    audit = run_key_provenance_audit(config, db)
    if not (audit or {}).get("counts"):
        return
    build = _confirm("Build the reversible provenance-correction plan")
    if not build:
        return
    payload = run_key_provenance_audit(
        config,
        db,
        build_plan=True,
        export_json=Path(_ask("JSON report path", "key_provenance_224.json")),
    )
    plan = (payload or {}).get("plan") or {}
    digest = str(plan.get("plan_sha256") or "")
    if not digest or not (plan.get("items") or []):
        print("  [i] No provenance correction is needed.")
        return
    if not _confirm(f"Apply the reason-only correction to exactly {len(plan['items'])} decision(s)"):
        print("  [i] Cancelled; nothing was changed.")
        return
    approval = _ask("Paste the plan digest to confirm", "")
    if approval.strip() != digest:
        print("  [!] Refused: the digest does not match. Nothing was changed.")
        return
    run_key_provenance_audit(
        config,
        db,
        apply=True,
        approval_sha256=approval.strip(),
        journal_path=Path(_ask("Journal path", "key_provenance_224.jsonl")),
        allow_local_apply=_confirm("Allow this local database write"),
        export_json=Path(_ask("JSON report path", "key_provenance_224_apply.json")),
    )


def _sheet_batch_menu(config: Config, db: Database, choice: str) -> None:
    """Options 60/61/62: prepare, review/approve ONE batch, reconcile/recover/resume."""
    if choice == "60":
        print("\n  This option only prepares a queue. It writes nothing to the Sheet.")
        print("  Recommended safe path: bpm-pilot / bpm-bulk (BPM-only fill-only, numeric integer BPMs, <=25 rows/batch).")
        mode = _ask(
            "Mode: bpm-pilot (recommended) / bpm-bulk / pilot / bulk",
            "bpm-pilot",
        ).strip().lower()
        bpm_only = mode in ("bpm-pilot", "bpm_pilot", "bpm-bulk", "bpm_bulk", "bpm")
        pilot = mode not in ("bulk", "b", "all", "bpm-bulk", "bpm_bulk")
        chosen_fields = ["bpm"] if bpm_only else None
        fill_only_choice = bool(bpm_only)
        label = ("bpm_pilot" if pilot else "bpm_bulk") if bpm_only else ("pilot" if pilot else "bulk")
        selected = None
        if pilot:
            raw = _ask("Exact file IDs, comma separated (max 25)", "") or ""
            selected = [item.strip() for item in raw.split(",") if item.strip()][:25]
            if not selected:
                print("[!] A pilot needs at least one exact file ID. Nothing was prepared.")
                return
            print(f"  PILOT: {len(selected)} exact ID(s). Only these rows can enter the queue.")
        else:
            print("  BULK: the whole write ledger. Approval later covers ONE batch, never all.")
        _safe(
            "Sheet batch queue",
            lambda: run_sheet_batches(
                config,
                db,
                action="prepare",
                scope=_ask("Library scope: all / source / vault", "all").lower(),
                selected_file_ids=selected,
                fields=chosen_fields,
                fill_only=fill_only_choice,
                label=label,
            ),
            config,
        )
    elif choice == "61":
        from .v225 import _export_root, discover_sheet_queues

        discovered = discover_sheet_queues(_export_root(config))
        for bad in discovered["skipped"]:
            print(f"  [!] Skipped unreadable queue file {bad['name']}: {bad['error']}")
        items = discovered["queues"]
        if not items:
            print("[!] No readable queue file. Run option 60 first.")
            print("[i] Nothing was written.")
            return
        print("\n  Queue files (chronological, newest last):")
        default_pick = len(items)
        for index, entry in enumerate(items, start=1):
            counts = entry["counts"]
            compat_tag = "" if entry["compatible"] else "  [LEGACY — RE-PREVIEW REQUIRED TO EXECUTE]"
            if entry["compatible"]:
                default_pick = index
            print(
                f"    {index}. {entry['name']}  v{entry['version']}  {entry['generated_utc'][:19]}Z  "
                f"label={entry['label'].upper()} batches={counts.get('batches', 0)} "
                f"rows={counts.get('rows', 0)} cells={counts.get('cells', 0)} "
                f"digest={entry['queue_sha256'][:12]}…{compat_tag}"
            )
        pick = _ask("Queue number to review", str(default_pick))
        if not str(pick).strip().isdigit() or not (1 <= int(str(pick).strip()) <= len(items)):
            print("[!] That is not a listed queue number. Nothing was read or written.")
            return
        chosen = items[int(str(pick).strip()) - 1]
        queue_path, queue = chosen["path"], chosen["queue"]
        label = chosen["label"]
        counts = chosen["counts"]
        print(f"\n  Queue:   {queue_path}")
        print(f"  Version: {chosen['version']} ({'compatible v2.2.7' if chosen['compatible'] else 'LEGACY — held from live execution'})")
        print(f"  Digest:  {queue.get('queue_sha256', '')}")
        if label == "pilot":
            print(
                f"  SCOPE:   PILOT — {counts.get('rows', 0)} exact row(s), "
                f"{counts.get('cells', 0)} cell(s)"
            )
        else:
            print("  SCOPE:   BULK — the approval covers ONE batch, never the whole queue")
        for item in queue.get("batches") or []:
            print(
                f"    {item['batch_id']:<14} rows={item['row_count']:<3} cells={item['cell_count']:<4} "
                f"digest={item['digest'][:16]}…"
            )
        default_batch = str(((queue.get("batches") or [{}])[0]).get("batch_id") or "")
        batch_id = _ask("Exact batch ID to review and approve", default_batch)
        print("\n  Exact payload of the chosen batch:")
        _safe(
            "Batch preview",
            lambda: run_sheet_batches(
                config, db, action="preview", queue_path=queue_path, batch_id=batch_id
            ),
            config,
        )
        if not _confirm("Approve exactly this batch digest and run it once"):
            print("[i] Not approved. Nothing was written.")
            return
        if not chosen["compatible"]:
            print(
                "[!] Held: this queue predates v2.2.7 policy enforcement (licensing, provenance, "
                "and subgenre lock safety). Run option 60 to prepare a fresh queue first."
            )
            return

        def _approve_and_run():
            run_sheet_batches(
                config,
                db,
                action="approve",
                queue_path=queue_path,
                confirm_sha256=str(queue.get("queue_sha256") or ""),
                batch_id=batch_id,
            )
            return run_sheet_batches(
                config,
                db,
                action="run",
                queue_path=queue_path,
                batch_id=batch_id,
            )

        _safe("Approve and run one batch", _approve_and_run, config)
    elif choice == "62":
        from .v225 import _export_root, discover_sheet_queues

        discovered = discover_sheet_queues(_export_root(config))
        for bad in discovered["skipped"]:
            print(f"  [!] Skipped unreadable queue file {bad['name']}: {bad['error']}")
        items = discovered["queues"]
        if not items:
            print("[!] No readable queue file. Run option 60 first.")
            return
        if len(items) == 1:
            chosen = items[0]
        else:
            print("\n  Queue files (chronological, newest last):")
            for index, entry in enumerate(items, start=1):
                counts = entry["counts"]
                compat_tag = "" if entry["compatible"] else "  [LEGACY — RECOVER ONLY]"
                print(
                    f"    {index}. {entry['name']}  v{entry['version']}  {entry['generated_utc'][:19]}Z  "
                    f"label={entry['label'].upper()} rows={counts.get('rows', 0)} cells={counts.get('cells', 0)} "
                    f"digest={entry['queue_sha256'][:12]}…{compat_tag}"
                )
            pick = _ask("Queue number to reconcile/recover", str(len(items)))
            if not str(pick).strip().isdigit() or not (1 <= int(str(pick).strip()) <= len(items)):
                print("[!] That is not a listed queue number. Nothing was written.")
                return
            chosen = items[int(str(pick).strip()) - 1]
        queue_path, queue = chosen["path"], chosen["queue"]
        print(f"\n  Queue:   {queue_path}")
        print(f"  Version: {chosen['version']}")
        print(f"  Digest:  {queue.get('queue_sha256', '')}")
        print("  Step 1 — reconcile the exact cells (read-only, writes nothing):")
        try:
            result = run_sheet_batches(config, db, action="reconcile", queue_path=queue_path)
        except Exception as exc:
            print(f"[!] Reconcile failed: {config.redact(exc)}")
            return
        needs = list(((result or {}).get("resume") or {}).get("needs_reconcile") or [])
        if needs:
            if _confirm(f"Read the recovery evidence for {needs[0]} (no write)"):
                _safe(
                    "Pilot recovery",
                    lambda: run_sheet_batches(
                        config, db, action="recover", queue_path=queue_path, batch_id=needs[0]
                    ),
                    config,
                )
            print("[i] A held batch is not resumed directly. Prepare a fresh queue (option 60) after not_written recovery.")
            return
        if not chosen["compatible"]:
            print("[i] Legacy queue cannot resume live writes. Run option 60 to prepare a fresh queue.")
            return
        print("  Step 2 — resume:")
        if not _confirm("Resume the approved pending batches now"):
            print("[i] Not resumed. Nothing was written.")
            return
        _safe(
            "Resume Sheet batch queue",
            lambda: run_sheet_batches(
                config,
                db,
                action="resume",
                queue_path=queue_path,
                max_batches=int(_ask("Maximum batches this run", "1") or "1"),
            ),
            config,
        )


def _print_advanced_menu(width: int) -> None:
    """Display the grouped legacy/advanced catalog (<=76 chars/line for Termux)."""
    print("-" * width)
    print("  ADVANCED / LEGACY TOOLS (all route through canonical v2.2.7 guards)")
    print("  LIBRARY PROCESSING")
    print("   1. Full library pass (resumable)")
    print("   2. Research the backlog (bounded)")
    print("   3. Acoustic analysis (bounded)")
    print("   4. Live progress monitor")
    print("   5. Master execution progress / export")
    print("   6. Targeted metadata recovery plan")
    print("   7. Apply approved metadata recovery")
    print("   8. Tempo accuracy audit (BPM)")
    print("   9. Parent eligibility before/after")
    print("  METADATA AND SHEETS")
    print("  10. Tracks column setup + dropdowns")
    print("  11. Manual genre/subgenre classification")
    print("  12. Machine suggestions preview")
    print("  13. Plan missing destination folders")
    print("  14. Create approved folders")
    print("  15. Whole-library audit")
    print("  16. Source membership reconciliation")
    print("  23. Metadata reconciliation (counts)")
    print("  27. Master Sheet write preview [legacy -> prefer 60]")
    print("  28. Execute approved Master Sheet plan [legacy -> prefer 61]")
    print("  29. Master Sheet rollback [legacy -> prefer 62]")
    print("  30. Manual key override")
    print("  31. Key sync — User Key -> locks")
    print("  32. Key recovery plan")
    print("  33. Key recovery research")
    print("  34. Key recovery apply")
    print("  35. Key hold audit (why keys are held)")
    print("  36. Key-only recovery (BPM preserved)")
    print("  37. HDRR policy audit")
    print("  40. Subgenre sync — plan movements")
    print("  41. Subgenre sync — execute approved plan")
    print("  42. Subgenre rollback")
    print("  43. Editable subgenre dropdown")
    print("  44. Unified completion dashboard")
    print("  ADVANCEMENT (v2.2.4)")
    print("  46. Guided advancement (assess -> approve -> apply -> report)")
    print("  47. Key provenance audit + reversible reason plan")
    print("  48. Parent routing audit (resolved but not routable)")
    print("  49. Suggested Subgenre workflow (HDRR)")
    print("  ORGANISATION")
    print("  24. Parent organisation preview (whole library)")
    print("  25. Execute approved parent plan")
    print("  26. Confirm a manual subgenre (genre untouched)")
    print("  38. Resume / reconcile master execution")
    print("  39. Roll back a master parent plan")
    print("  45. Legacy bounded parent batch plan (<=25, one batch)")
    print("  SYSTEM")
    print("  17. Reliability diagnostics (stalls, phantom runs)")
    print("  18. Provider registry & licensing")
    print("  19. Status & diagnostics")
    print("  20. Verified database backup")
    print("  21. Credentials & Google authentication wizard")
    print("  22. Run an isolated benchmark")
    print("  v2.2.5 WORKSTREAMS")
    print("  50. Acoustic operating mode + work plan")
    print("  51. Catalogue BPM/key authority + provider permissions")
    print("  52. Field-specific research plan (whole library)")
    print("  53. HDRR specialist authority + parent reassessment")
    print("  54. Unified authority report (all consumers)")
    print("  55. Master Sheet field plan (independent eligibility)")
    print("  56. Parent movement plan (local-first, measured)")
    print("  57. Work report (count reconciliation)")
    print("  58. Export directory & manifest")
    print("  59. Guided workflow v2.2.5 (assess -> plan -> approve)")
    print("  v2.2.8 CANONICAL EXECUTION & TRUST CALIBRATION")
    print("  60. Prepare Sheet write batches (recommended: BPM-only fill-only)")
    print("  61. Review, approve & run ONE Sheet batch (typed read-back)")
    print("  62. Reconcile / recover / resume the Sheet batch queue")
    print("  63. Genre & HDRR quality diagnostics")
    print("  64. BPM cell type audit & optional type-only repair (read-only)")
    print("  65. Field-level trust benchmark & calibration (read-only)")
    print("  LEGACY RECONCILIATION (read-only audit & review)")
    print("  66. Legacy audit: baseline, field reconciliation & folder check")
    print("  67. Legacy review: inspect findings, tracker & human review list")
    print("  68. Legacy reconcile preview: scoped proposals (never executes)")
    print("  AI KEY VERIFICATION (optional, free-only, read-only)")
    print("  69. AI status: OpenRouter key/quota diagnostics & cache stats")
    print("  70. AI verify: key-first offline preview / bounded free-only run")
    print("  GOOGLE METADATA RECOVERY (Serper, read-only)")
    print("  71. Google metadata status: key presence & cache stats")
    print("  72. Google metadata recovery: dry-run / bounded research")
    print("-" * width)


def main_menu(config: Config, db: Database) -> None:
    """Main interactive terminal interface with Ctrl+C safety."""
    while True:
        try:
            inv = db.get_inventory_summary()
            env_info = detect_environment()
            width = min(max(get_terminal_width(), 52), 76)

            sono = "set" if config.sonovault_api_key else "unset"
            gsbpm = "set" if config.getsongbpm_api_key else "unset"
            print("=" * width)
            print(f"  MUSICVAULT v{__version__} — LIBRARY WORKBENCH")
            print("=" * width)
            print(f"  Env:        {env_info.short_label()}")
            print(
                f"  Inventory:  {inv['live_source_tracks']} source | "
                f"{inv.get('destination_tracks', 0)} vault | "
                f"{inv['live_ready_identity']} ready | {inv['quarantined_records']} quarantined"
            )
            print(f"  Providers:  SonoVault:{sono} | GetSongBPM:{gsbpm}")
            print("  Safety:     preview-first; every write needs an exact hash and a journal")
            print("              no automatic apply on menu launch")
            print("-" * width)
            print("  CORE WORKFLOW (v2.2.7 — ONE POLICY, SQLITE-BACKED)")
            print("  60. Sheets: Preview & prepare bounded batches (BPM-only default)")
            print("  61. Sheets: Review, approve & execute ONE metadata-only batch")
            print("  62. Sheets: Verify, reconcile & recover queue (read-only)")
            print("  56. Routing: Preview Vault parent moves (exact executor parity)")
            print("  25. Routing: Execute approved parent batch (<=25 files, read-back)")
            print("  20. Backup: Verified SQLite database backup (non-destructive)")
            print("  19. Status, licensing & exports diagnostics")
            print("   a. Advanced / legacy tools (1-72: 71-72 Google Metadata)")
            print("   0. Exit")
            print("=" * width)

            choice = input("Select an option [60/61/62/56/25/20/19/a/0 or 1-72]: ").strip().lower()
            if choice == "a":
                _print_advanced_menu(width)
                choice = input("Select legacy/advanced option [0-72]: ").strip().lower()
            if choice in ("0", "q", "exit"):
                print("\nExiting MusicVault. Checkpoints are preserved.\n")
                break
            if choice == "1":
                _safe("Full library pass", lambda: _pipeline(config, db), config)
                _pause()
            elif choice == "2":
                limit = int(_ask("Tracks to research", "10") or "10")
                _safe("Research", lambda: run_research(config, db, limit=limit), config)
                _pause()
            elif choice == "3":
                limit = int(_ask("Tracks to analyse", "10") or "10")
                from .commands import run_analyze_acoustic

                _safe(
                    "Acoustic analysis",
                    lambda: run_analyze_acoustic(config, db, limit=limit, dry_run=False),
                    config,
                )
                _pause()
            elif choice == "4":
                _safe("Progress monitor", lambda: _progress(config), config)
                _pause()
            elif choice == "5":
                _safe("Master execution progress", lambda: _master_progress(config, db), config)
                _pause()
            elif choice == "6":
                _safe("Metadata recovery plan", lambda: _recovery_plan(config, db), config)
                _pause()
            elif choice == "7":
                _safe("Metadata recovery apply", lambda: _recovery_apply(config, db), config)
                _pause()
            elif choice == "8":
                _safe(
                    "Tempo audit",
                    lambda: run_tempo_audit(config, db, scope=_ask("Scope: all / source / vault", "all").lower()),
                    config,
                )
                _pause()
            elif choice == "9":
                _safe(
                    "Eligibility comparison",
                    lambda: run_eligibility_comparison(
                        config, db, scope=_ask("Scope: all / source / vault", "all").lower()
                    ),
                    config,
                )
                _pause()
            elif choice == "10":
                _safe("Tracks column setup", lambda: run_sheet_setup(config), config)
                _pause()
            elif choice == "11":
                _safe("Manual classification preview", lambda: run_manual_classify(config, db), config)
                _pause()
            elif choice == "12":
                _safe("Suggestions preview", lambda: run_suggestion_sync(config, db), config)
                _pause()
            elif choice == "13":
                _safe("Folder plan", lambda: _folder_plan(config, db), config)
                _pause()
            elif choice == "14":
                _safe("Folder creation", lambda: _folder_execute(config, db), config)
                _pause()
            elif choice == "15":
                _safe("Library audit", lambda: run_library_audit(config, db, scope="all"), config)
                _pause()
            elif choice == "16":
                _safe(
                    "Source reconciliation",
                    lambda: run_inventory_reconcile(config, db, sample_limit=25),
                    config,
                )
                _pause()
            elif choice == "17":
                _safe("Reliability diagnostics", lambda: run_reliability(config, db), config)
                _pause()
            elif choice == "18":
                _safe("Provider registry", lambda: run_providers(config), config)
                _pause()
            elif choice == "19":
                _safe("Status", lambda: run_status(config, db), config)
                _pause()
            elif choice == "20":
                _safe("Backup", lambda: run_backup(config, db, label="menu_manual"), config)
                _pause()
            elif choice == "21":
                _safe("Setup wizard", lambda: run_setup_wizard(config), config)
                _pause()
            elif choice == "22":
                _safe("Benchmark", lambda: run_benchmark(config, db, sample_size=10), config)
                _pause()
            elif choice == "23":
                _safe("Metadata reconciliation", lambda: run_metadata_report(config, db, scope="all"), config)
                _pause()
            elif choice == "24":
                _safe("Parent organisation preview", lambda: _parent_route_preview(config, db), config)
                _pause()
            elif choice == "25":
                _safe("Parent organisation execute", lambda: _parent_route_execute(config, db), config)
                _pause()
            elif choice == "26":
                _safe("Manual subgenre confirmation", lambda: _manual_subgenre_confirm(config, db), config)
                _pause()
            elif choice == "27":
                _safe("Master Sheet preview", lambda: _master_sheet_plan(config, db), config)
                _pause()
            elif choice == "28":
                _safe("Master Sheet execute", lambda: _master_sheet_execute(config, db), config)
                _pause()
            elif choice == "29":
                _safe("Master Sheet rollback", lambda: _master_sheet_rollback(config, db), config)
                _pause()
            elif choice == "30":
                _safe("Manual key override", lambda: _key_override(config, db), config)
                _pause()
            elif choice == "31":
                _safe("Key sync", lambda: _key_sync(config, db), config)
                _pause()
            elif choice == "32":
                _safe("Key recovery plan", lambda: run_key_recovery(config, db, scope="all"), config)
                _pause()
            elif choice == "33":
                scope = _ask("Scope (all/source/vault)", "all")
                limit = int(_ask("Maximum tracks", "25") or "25")
                _safe(
                    "Key recovery research",
                    lambda: run_key_recovery(config, db, scope=scope, limit=limit, research=True),
                    config,
                )
                _pause()
            elif choice == "34":
                _safe("Key recovery apply", lambda: _key_recovery_apply(config, db), config)
                _pause()
            elif choice == "35":
                _safe("Key hold audit", lambda: _key_hold_audit(config, db), config)
                _pause()
            elif choice == "36":
                _safe("Key-only recovery", lambda: _key_only_recovery(config, db), config)
                _pause()
            elif choice == "37":
                _safe("HDRR policy audit", lambda: run_hdrr_policy_audit(config, db), config)
                _pause()
            elif choice == "38":
                _safe("Master parent reconcile", lambda: _parent_reconcile(config, db), config)
                _pause()
            elif choice == "39":
                _safe("Master parent rollback", lambda: _parent_rollback(config, db), config)
                _pause()
            elif choice == "40":
                _safe("Subgenre move plan", lambda: _subgenre_plan(config, db), config)
                _pause()
            elif choice == "41":
                _safe("Subgenre execute", lambda: _subgenre_execute(config, db), config)
                _pause()
            elif choice == "42":
                _safe("Subgenre rollback", lambda: _subgenre_rollback(config, db), config)
                _pause()
            elif choice == "43":
                _safe("Editable subgenre dropdown", lambda: _subgenre_dropdown(config, db), config)
                _pause()
            elif choice == "44":
                _safe(
                    "Completion dashboard",
                    lambda: run_completion_dashboard(
                        config,
                        db,
                        scope=_ask("Scope: all / source / vault", "all").lower(),
                        export_json=Path(_ask("JSON report path", "completion_report_223.json")),
                        export_csv=Path(_ask("CSV report path", "completion_report_223.csv")),
                    ),
                    config,
                )
                _pause()
            elif choice == "46":
                _safe("Guided advancement", lambda: _guided_advance(config, db), config)
                _pause()
            elif choice == "47":
                _safe("Key provenance audit", lambda: _key_provenance(config, db), config)
                _pause()
            elif choice == "48":
                _safe(
                    "Parent routing audit",
                    lambda: run_parent_routing_audit(
                        config,
                        db,
                        scope=_ask("Scope: all / source / vault", "all").lower(),
                        export_json=Path(_ask("Report path", "parent_routing_audit_224.json")),
                    ),
                    config,
                )
                _pause()
            elif choice == "49":
                _safe(
                    "Suggested Subgenre workflow",
                    lambda: run_suggested_subgenre(
                        config,
                        db,
                        scope=_ask("Scope: all / source / vault", "all").lower(),
                        export_json=Path(_ask("Report path", "suggested_subgenre_224.json")),
                    ),
                    config,
                )
                _pause()
            elif choice == "45":
                _safe(
                    "Legacy bounded parent batch plan",
                    lambda: run_parent_route_batch_plan(
                        config,
                        db,
                        scope=_ask("Scope: all / source / vault", "all").lower(),
                        max_items=int(_ask("Batch size (1-25)", "10") or "10"),
                        export_json=Path(_ask("Save the plan to", "parent_route_batch_plan_223.json")),
                    ),
                    config,
                )
                _pause()
            elif choice == "50":
                _safe(
                    "Acoustic modes",
                    lambda: run_acoustic_modes(
                        config,
                        db,
                        mode=_ask("Mode: targeted / disabled / missing_evidence / outdated_evidence / full", "targeted").lower(),
                        scope=_ask("Scope: all / source / vault", "all").lower(),
                        export=_yes("Export the plan"),
                    ),
                    config,
                )
                _pause()
            elif choice == "51":
                _safe(
                    "Catalogue authority",
                    lambda: run_catalogue_authority(
                        config,
                        db,
                        file_id=_ask("Exact file ID (blank shows permissions and reference cases)") or None,
                        scope=_ask("Scope: all / source / vault", "all").lower(),
                        export=_yes("Export the report"),
                    ),
                    config,
                )
                _pause()
            elif choice == "52":
                _safe(
                    "Research plan",
                    lambda: run_research_plan(
                        config,
                        db,
                        scope=_ask("Scope: all / source / vault", "all").lower(),
                        export=_yes("Export the plan"),
                    ),
                    config,
                )
                _pause()
            elif choice == "53":
                _safe(
                    "HDRR authority",
                    lambda: run_hdrr_authority(
                        config,
                        db,
                        suggestions_path=(
                            Path(_ask("Suggestion export path (blank uses stored HDRR evidence)"))
                            if _ask("Load a suggestion export", "no").lower() in ("yes", "y")
                            else None
                        ),
                        export=_yes("Export the report"),
                    ),
                    config,
                )
                _pause()
            elif choice == "54":
                _safe(
                    "Authority report",
                    lambda: run_authority_report(
                        config,
                        db,
                        scope=_ask("Scope: all / source / vault", "all").lower(),
                        export=_yes("Export the report"),
                    ),
                    config,
                )
                _pause()
            elif choice == "55":
                live = _ask("Read the live Tracks tab (yes/no)", "yes").lower() in ("yes", "y")
                _safe(
                    "Sheet field plan",
                    lambda: run_sheet_field_plan(
                        config,
                        db,
                        scope=_ask("Scope: all / source / vault", "all").lower(),
                        live=live,
                        export=_yes("Export the plan"),
                    ),
                    config,
                )
                print("  To act on this plan, use option 60 to prepare bounded batches.")
                _pause()
            elif choice == "56":
                _safe(
                    "Parent movement plan",
                    lambda: run_parent_plan(
                        config,
                        db,
                        scope=_ask("Scope: all / source / vault", "all").lower(),
                        export=_yes("Export the plan"),
                    ),
                    config,
                )
                _pause()
            elif choice == "57":
                _safe("Work report", lambda: run_work_report(config, db), config)
                _pause()
            elif choice == "58":
                _safe("Export directory", lambda: run_export_status(config), config)
                _pause()
            elif choice == "59":
                _safe(
                    "Guided workflow v2.2.5",
                    lambda: run_guided_workflow(
                        config,
                        db,
                        scope=_ask("Scope: all / source / vault", "all").lower(),
                        export=_yes("Export the preview"),
                    ),
                    config,
                )
                _pause()
            elif choice in ("60", "61", "62"):
                _sheet_batch_menu(config, db, choice)
                _pause()
            elif choice == "63":
                _safe(
                    "Genre quality diagnostics",
                    lambda: run_genre_quality(
                        config,
                        db,
                        scope=_ask("Scope: all / source / vault", "all").lower(),
                        export=_yes("Export the diagnostics"),
                    ),
                    config,
                )
                _pause()
            elif choice == "64":
                propose = _confirm("Also generate an optional digest-bound type-only repair queue (not executed)")
                selected_ids = None
                if propose:
                    raw_ids = _ask("Optional exact file IDs, comma separated (blank = all repairable)", "") or ""
                    parsed_ids = [item.strip() for item in raw_ids.split(",") if item.strip()]
                    selected_ids = parsed_ids or None
                _safe(
                    "BPM raw cell type audit",
                    lambda: run_bpm_type_audit(
                        config,
                        db,
                        propose_repair=propose,
                        selected_file_ids=selected_ids,
                        export=_yes("Export the BPM type audit"),
                    ),
                    config,
                )
                _pause()
            elif choice == "65":
                _safe(
                    "Trust benchmark & calibration",
                    lambda: run_trust_benchmark(
                        config,
                        db,
                        scope=_ask("Scope: all / source / vault", "all").lower(),
                        export=_yes("Export the trust benchmark report"),
                    ),
                    config,
                )
                _pause()
            elif choice == "66":
                scope = _ask("Scope: all / source / vault", "all").lower()
                live_s = _ask("Read live Tracks Sheet & tabs (yes/no)", "no").lower() in ("yes", "y")
                live_d = _ask("Read live Drive ancestry (yes/no)", "no").lower() in ("yes", "y")
                run_id = _ask("Optional run ID for resume (blank = new timestamp)", "") or None
                _safe(
                    "Legacy metadata audit",
                    lambda: run_legacy_audit(
                        config,
                        db,
                        scope=scope,
                        run_id=run_id,
                        live_sheet=live_s,
                        live_drive=live_d,
                        export=True,
                    ),
                    config,
                )
                _pause()
            elif choice == "67":
                disp = _ask("Filter disposition (blank = review queue)", "") or ""
                fld = _ask("Filter field (genre/subgenre/bpm/key or blank)", "") or ""
                lim = int(_ask("Rows to display", "25") or "25")
                _safe(
                    "Legacy reconciliation review",
                    lambda: run_legacy_review(
                        config,
                        disposition=disp,
                        field=fld,
                        limit=lim,
                    ),
                    config,
                )
                _pause()
            elif choice == "68":
                surf = _ask(
                    "Surface: state-registration / metadata-corrections / bpm-type-repair / folder-integrity",
                    "state-registration",
                ).lower()
                raw_ids = _ask("Optional exact file IDs, comma separated (blank = all eligible)", "") or ""
                sel_ids = [item.strip() for item in raw_ids.split(",") if item.strip()] or None
                max_r = int(_ask("Cap rows/items (1-25)", "5") or "5")
                _safe(
                    "Legacy reconcile preview",
                    lambda: run_legacy_reconcile_preview(
                        config,
                        db,
                        surface=surf,
                        file_ids=sel_ids,
                        max_rows=max_r,
                    ),
                    config,
                )
                _pause()
            elif choice == "69":
                chk = _ask("Query live OpenRouter /api/v1/key quota (yes/no)", "no").lower() in ("yes", "y")
                _safe("AI key status", lambda: run_ai_status(config, check_quota=chk), config)
                _pause()
            elif choice == "70":
                fld = _ask("Field: key / bpm / genre / all", "key").lower()
                scp = _ask("Scope: all / source / vault", "all").lower()
                lim = int(_ask("Limit (default 25)", "25") or "25")
                net = _confirm("Allow bounded FREE-ONLY OpenRouter network calls (default No = offline preview)")
                _safe(
                    "AI key verification",
                    lambda: run_ai_verify(
                        config,
                        db,
                        field=fld,
                        scope=scp,
                        limit=lim,
                        allow_network=net,
                        export=True,
                    ),
                    config,
                )
                _pause()
            elif choice == "71":
                _safe("Google metadata status", lambda: run_serper_status(config), config)
                _pause()
            elif choice == "72":
                fld = _ask("Fields: all / bpm-key / genre / release / bpm / key", "all").lower()
                scp = _ask("Scope: all / source / vault", "all").lower()
                lim = int(_ask("Limit (default 10)", "10") or "10")
                net = _confirm("Allow bounded Serper Google network calls (default No = dry-run)")
                cap = int(_ask("Per-run credit cap (default 25)", "25") or "25")
                _safe(
                    "Google metadata recovery",
                    lambda: run_serper_research(
                        config,
                        db,
                        fields=fld,
                        scope=scp,
                        limit=lim,
                        allow_network=net,
                        max_credits=cap,
                        export=True,
                    ),
                    config,
                )
                _pause()
            else:
                print("[!] Enter a valid option number (0-72).")
        except (KeyboardInterrupt, EOFError):
            print("\n[i] Interrupted cleanly. Checkpoints preserved.\n")
            break
