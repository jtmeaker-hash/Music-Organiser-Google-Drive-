"""Interactive MusicVault menu (v2.2.0).

The original interface was a short numbered list; later releases added read-only letters until two
actions collided on ``S`` and several operations were only reachable by remembering a subcommand.
This menu groups the routine workflow by task, gives every operation exactly one reachable entry, and
keeps the same safety contract: nothing writes without an explicit approval typed at a prompt, no
option launches an unrequested scan, and every preview states that it is a preview.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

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
    run_subgenre_sync,
    run_suggestion_sync,
    run_vault_folder_execute,
    run_vault_folder_plan,
)
from .formatting import get_terminal_width
from .wizard import run_setup_wizard


def _pause() -> None:
    input("\nPress ENTER to return to the menu...")


def _ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    raw = input(f"{prompt}{suffix}: ").strip()
    return raw or default


def _confirm(prompt: str) -> bool:
    return _ask(f"{prompt} (yes/no)", "no").strip().lower() in ("yes", "y")


def _safe(label: str, fn: Any, config: Config) -> None:
    try:
        fn()
    except Exception as exc:  # a menu action must never take the whole session down
        print(f"[!] {label} failed: {config.redact(exc)}")


def _pipeline(config: Config, db: Database) -> None:
    """Bounded, resumable full-library pass: scan, hydrate, research, preview.

    Each stage keeps its own checkpoint, so stopping and choosing this option again resumes from the
    last completed record. Nothing is applied: the preview is read-only.
    """
    if not _confirm("Run the bounded full-library pass (scan, hydrate, research, preview)"):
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


def _parent_route_preview(config: Config, db: Database) -> None:
    scope = _ask("Scope (all/source/vault)", "all")
    limit = int(_ask("Maximum moves in this batch (1-25)", "10") or "10")
    export = _ask("Save this plan to a JSON file", "parent_route_plan_222.json")
    plan = run_parent_route_batch_plan(
        config,
        db,
        scope=scope,
        max_items=limit,
        export_json=Path(export) if export else None,
    )
    if plan.get("mode") == "error":
        return
    print("  [i] Review the plan file; execution is a separate, explicit approval.")


def _parent_route_execute(config: Config, db: Database) -> None:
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
        journal=Path(journal),
    )


def _manual_subgenre_confirm(config: Config, db: Database) -> None:
    raw = _ask("Exact Drive file IDs, comma-separated")
    subgenre = _ask("Confirmed subgenre (e.g. Frenchtempo / Hybrid)")
    if not raw or not subgenre:
        print("[!] Both the file IDs and the subgenre are required.")
        return
    preview = run_manual_subgenre_confirmation(
        config,
        db,
        file_ids=[f.strip() for f in raw.split(",") if f.strip()],
        subgenre=subgenre,
    )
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
        file_ids=[f.strip() for f in raw.split(",") if f.strip()],
        subgenre=subgenre,
        apply=True,
        approval_hash=str(preview.get("preview_hash") or ""),
        journal_path=Path(journal) if journal else None,
    )


def _progress(config: Config) -> None:
    from ..db import Database as _Database
    from .progress_report import run_progress

    run_progress(
        config,
        _Database(config.db_path, initialize=False, read_only=True),
        once=True,
        watch=False,
        interval=2.0,
        width=0,
        export_json=None,
    )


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
            print(
                "  Safety:     preview-first; every write needs an exact hash, a journal and a switch"
            )
            print("              no automatic apply on menu launch")
            print("-" * width)
            print("  RUN")
            print("   1. Full library pass (scan → hydrate → research → preview; resumable)")
            print("   2. Research the backlog (bounded)")
            print("   3. Acoustic analysis (bounded)")
            print("   4. Live progress monitor (read-only)")
            print("  KEY RECOVERY")
            print("   5. Key recovery plan (read-only)")
            print("   6. Key recovery research (licensed providers)")
            print("   7. Key recovery apply (approved)")
            print("   8. Manual key override (24 Camelot values)")
            print("  SHEETS")
            print("   9. Key sync — User Key → locks (approved)")
            print("  10. Tracks column setup + dropdowns")
            print("  11. Manual genre/subgenre classification preview")
            print("  12. Machine suggestions preview")
            print("  VAULT")
            print("  13. Plan missing destination folders (read-only)")
            print("  14. Create approved folders")
            print("  15. Whole-library audit")
            print("  16. Source membership reconciliation")
            print("  23. Metadata reconciliation (why counts differ)")
            print("  ORGANISATION")
            print("  24. Parent organisation preview (full library)")
            print("  25. Execute an approved parent plan")
            print("  26. Confirm a manual subgenre (genre untouched)")
            print("  SYSTEM")
            print("  17. Reliability diagnostics (stalls, phantom runs)")
            print("  18. Provider registry & licensing")
            print("  19. Status & diagnostics")
            print("  20. Verified database backup")
            print("  21. Credentials & Google authentication wizard")
            print("  22. Run an isolated benchmark")
            print("   0. Exit")
            print("=" * width)

            choice = input("Select an option [0-26]: ").strip().lower()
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
                _safe("Key recovery plan", lambda: run_key_recovery(config, db, scope="all"), config)
                _pause()
            elif choice == "6":
                scope = _ask("Scope (all/source/vault)", "all")
                limit = int(_ask("Maximum tracks", "25") or "25")
                _safe(
                    "Key recovery research",
                    lambda: run_key_recovery(
                        config, db, scope=scope, limit=limit, research=True
                    ),
                    config,
                )
                _pause()
            elif choice == "7":
                _safe("Key recovery apply", lambda: _key_recovery_apply(config, db), config)
                _pause()
            elif choice == "8":
                _safe("Manual key override", lambda: _key_override(config, db), config)
                _pause()
            elif choice == "9":
                _safe("Key sync", lambda: _key_sync(config, db), config)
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
            else:
                print("[!] Enter a number from 0 to 26.")
        except (KeyboardInterrupt, EOFError):
            print("\n[i] Interrupted cleanly. Checkpoints preserved.\n")
            break
