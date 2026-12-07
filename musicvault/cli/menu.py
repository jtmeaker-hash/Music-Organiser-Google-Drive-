"""
Responsive Interactive Terminal Interface for Music Vault Manager v2.0.4.
Preserves options 1-6 workflow slots, adds bounded Hydrate, Local Status, Backup, and Recovery Preview,
and enforces read-only cloud safety (no live Drive moves or Sheet writes in v2.0.4).
"""
from .. import __version__
from ..config import Config
from ..db import Database
from ..termux import detect_environment
from .commands import (
    run_backup,
    run_benchmark,
    run_hydrate,
    run_inventory_reconcile,
    run_library_audit,
    run_parent_route_batch_plan,
    run_parent_route_plan,
    run_sheet_row_repair,
    run_preview,
    run_manual_classify,
    run_reconcile_id_sets,
    run_recover_research,
    run_research,
    run_scan,
    run_sheet_setup,
    run_status,
    run_subgenre_sync,
    run_suggestion_sync,
)
from .formatting import get_terminal_width
from .wizard import run_setup_wizard


def main_menu(config: Config, db: Database) -> None:
    """Main interactive terminal interface loop with Ctrl+C safety."""
    while True:
        try:
            inv = db.get_inventory_summary()
            env_info = detect_environment()
            width = min(max(get_terminal_width(), 44), 68)

            sono_st = "✓ Set" if config.sonovault_api_key else "✗ Unset"
            am_st = "✓ Set" if config.audiometa_api_key else "✗ Unset"
            dc_st = "✓ Set" if config.discogs_token else "✗ Unset"

            print("=" * width)
            print(f"  MUSIC VAULT MANAGER v{__version__} (READ-ONLY CANDIDATE)")
            print("=" * width)
            print(f"  Env:       {env_info.short_label()}")
            print(
                f"  Inventory: {inv['live_source_tracks']} source | "
                f"{inv.get('destination_tracks', 0)} vault | "
                f"{inv['live_ready_identity']} ready | "
                f"{inv['quarantined_records']} quarantined"
            )
            print(f"  Providers: SonoVault:{sono_st} | AudioMeta:{am_st} | Discogs:{dc_st}")
            write_gate = (
                "preview only"
                if getattr(config, "dry_run", True)
                else "writes require an exact approved hash + journal"
            )
            print(f"  Safety:    {write_gate} | no automatic apply on menu launch")
            print("-" * width)
            print("  1. Run 10-Track Control Benchmark (Isolated Fixture)")
            print("  2. Run 50-Track Benchmark Check (Isolated Fixture)")
            print("  3. Scan Google Drive Source Inventory (Read-Only)")
            print("  4. Run Resumable Online Metadata Research (Limit 10)")
            print("  5. View Live Sheets & Drive Organisation Preview (Read-Only)")
            print("  6. Setup Credentials & Google Authentication Wizard")
            print("  7. Hydrate Audio Metadata Tags (Bounded 10 / 32 MiB)")
            print("  8. View Local Status & Diagnostics (No Network)")
            print("  9. Create Verified SQLite Database Backup")
            print("  R. Preview Selective Research Recovery (Dry-Run)")
            print("  U. Preview Manual Subgenre Sync & Dropdown (Read-Only)")
            print("  G. Preview Manual Genre + Subgenre Classification (Read-Only)")
            print("  I. Reconcile Local vs Tracks Drive IDs (Read-Only)")
            print("  T. Preview Safe Tracks Column Setup (Read-Only)")
            print("  S. Preview Machine Suggestions for Tracks (Read-Only)")
            print("  V. Reconcile Source Membership vs Live Drive (Read-Only)")
            print("  P. Build Parent-Only Route Plan (Read-Only; exact IDs)")
            print("  L. Audit the Whole Library, Source + Vault (Read-Only, 0 writes)")
            print("  M. Preview Missing Tracks Rows (Read-Only; apply is separate)")
            print("  K. Build Bulk Parent Route Plan (Read-Only; source + Vault)")
            print("  0. Exit")
            print("=" * width)

            choice = input("Select an option [0-9, R, U, G, I, T, S, V, P, L, M, K]: ").strip().lower()

            if choice == "1":
                run_benchmark(config, db, sample_size=10)
                input("\nPress ENTER to return to menu...")
            elif choice == "2":
                run_benchmark(config, db, sample_size=50)
                input("\nPress ENTER to return to menu...")
            elif choice == "3":
                run_scan(config, db)
                input("\nPress ENTER to return to menu...")
            elif choice == "4":
                run_research(config, db, limit=10)
                input("\nPress ENTER to return to menu...")
            elif choice == "5":
                run_preview(config, db, limit=25)
                input("\nPress ENTER to return to menu...")
            elif choice == "6":
                run_setup_wizard(config)
                input("\nPress ENTER to return to menu...")
            elif choice in ("7", "h", "hydrate"):
                run_hydrate(config, db, limit=10, max_mib=32.0, allow_full_download=False)
                input("\nPress ENTER to return to menu...")
            elif choice in ("8", "s", "status"):
                run_status(config, db)
                input("\nPress ENTER to return to menu...")
            elif choice in ("9", "b", "backup"):
                run_backup(config, db, label="menu_manual")
                input("\nPress ENTER to return to menu...")
            elif choice in ("r", "recover", "recover-research"):
                run_recover_research(config, db, apply=False)
                input("\nPress ENTER to return to menu...")
            elif choice in ("u", "subgenre", "subgenre-sync"):
                try:
                    run_subgenre_sync(config, db)
                except Exception as exc:
                    print(f"[!] Subgenre sync preview failed: {config.redact(exc)}")
                input("\nPress ENTER to return to menu...")
            elif choice in ("g", "genre", "manual-classify"):
                try:
                    run_manual_classify(config, db)
                except Exception as exc:
                    print(f"[!] Manual classification preview failed: {config.redact(exc)}")
                input("\nPress ENTER to return to menu...")
            elif choice in ("i", "ids", "reconcile-id-sets"):
                try:
                    run_reconcile_id_sets(config, db, sample_limit=25)
                except Exception as exc:
                    print(f"[!] ID-set reconciliation failed: {config.redact(exc)}")
                input("\nPress ENTER to return to menu...")
            elif choice in ("t", "setup", "sheet-setup"):
                try:
                    run_sheet_setup(config)
                except Exception as exc:
                    print(f"[!] Tracks column setup preview failed: {config.redact(exc)}")
                input("\nPress ENTER to return to menu...")
            elif choice in ("s", "suggestions", "suggestion-sync"):
                try:
                    run_suggestion_sync(config, db)
                except Exception as exc:
                    print(f"[!] Suggestion preview failed: {config.redact(exc)}")
                input("\nPress ENTER to return to menu...")
            elif choice in ("v", "reconcile-source", "inventory-reconcile"):
                try:
                    run_inventory_reconcile(config, db, sample_limit=25)
                except Exception as exc:
                    print(f"[!] Source reconciliation failed: {config.redact(exc)}")
                input("\nPress ENTER to return to menu...")
            elif choice in ("p", "parent-route", "parent-route-plan"):
                raw = input("Exact Drive file ID(s), comma-separated (max 2): ").strip()
                ids = [item.strip() for item in raw.split(",") if item.strip()]
                try:
                    if not ids:
                        print("[!] No exact IDs given; the plan never expands scope.")
                    elif len(ids) > 2:
                        print("[!] The initial parent-only pilot accepts at most two exact IDs.")
                    else:
                        run_parent_route_plan(config, db, file_ids=ids)
                except Exception as exc:
                    print(f"[!] Parent-route plan failed: {config.redact(exc)}")
                input("\nPress ENTER to return to menu...")
            elif choice in ("l", "audit", "library-audit"):
                try:
                    run_library_audit(config, db, scope="all")
                except Exception as exc:
                    print(f"[!] Library audit failed: {config.redact(exc)}")
                input("\nPress ENTER to return to menu...")
            elif choice in ("m", "missing-rows", "sheet-row-repair"):
                try:
                    run_sheet_row_repair(config, db, scope="all")
                except Exception as exc:
                    print(f"[!] Missing-row preview failed: {config.redact(exc)}")
                input("\nPress ENTER to return to menu...")
            elif choice in ("k", "bulk-route", "parent-route-batch-plan"):
                try:
                    run_parent_route_batch_plan(config, db, scope="all", max_items=10)
                except Exception as exc:
                    print(f"[!] Bulk parent-route plan failed: {config.redact(exc)}")
                input("\nPress ENTER to return to menu...")
            elif choice in ("0", "q", "exit"):
                print("\nExiting Music Vault Manager. Goodbye!\n")
                break
            else:
                print(
                    f"[!] Invalid option. Enter 0-9, R, U, G, I, T, S, V, P, L, M or K "
                    f"(writes still need a separate approved command in v{__version__})."
                )
        except (KeyboardInterrupt, EOFError):
            print("\n[i] Interrupted cleanly. Checkpoints preserved. Goodbye!\n")
            break
