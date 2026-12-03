"""
Command implementations for Music Vault Manager v2.0.4 (Read-only library processing).
Implements local status diagnostics, verified DB backups, transactional inventory scanning,
bandwidth-bounded audio hydration, resumable online research, selective dry-run-first recovery,
real read-only Sheets/Drive preview, and isolated offline benchmarks.
"""
import logging
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from .. import __version__
from ..auth import GoogleAuthManager
from ..config import Config
from ..core.artist_rules import (
    ARTIST_RULES_HEADERS,
    approve_artist_rule_suggestion,
    artist_rule_to_sheet_row,
    ensure_default_artist_rules,
    flag_existing_rows_against_approved_rules,
    learn_artist_rule_suggestions,
    load_artist_rules,
    reject_artist_rule_suggestion,
)
from ..core.sheets_sync import (
    build_tracks_write_preview,
    execute_approved_tracks_writes,
    rollback_sheets_manifest,
    sync_artist_rules_to_sheet,
)
from ..core.hydrator import hydrate_live_inventory
from ..core.inventory import scan_root
from ..core.organizer import evaluate_live_preview
from ..core.replay import execute_offline_research_replay
from ..core.researcher import execute_research_batch
from ..db import Database, DatabaseMigrationError
from ..fixtures.benchmarks import execute_isolated_benchmark
from ..models import Track
from ..services.drive import DriveService
from ..services.sheets import ControlledSheetsService, SheetsService
from ..termux import detect_environment, termux_wake_lock
from .formatting import (
    export_safe_csv,
    export_safe_json,
    format_mib,
    get_terminal_width,
    render_responsive_records,
    short_file_id,
)

logger = logging.getLogger("musicvault.commands")


def run_status(
    config: Config,
    db: Database,
    verbose: bool = False,
    export_json: Optional[Path] = None,
    export_csv: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Read-only local status & diagnostic report (ZERO network calls).
    """
    env_info = detect_environment()
    db_ok, db_msg = db.verify_integrity()
    inv = db.get_inventory_summary()

    inv_for_report = dict(inv)
    if isinstance(inv_for_report.get("last_scan"), dict):
        ls_copy = dict(inv_for_report["last_scan"])
        ls_copy["source_folder_id"] = short_file_id(ls_copy.get("source_folder_id", ""), verbose=verbose)
        inv_for_report["last_scan"] = ls_copy

    report: Dict[str, Any] = {
        "version": __version__,
        "build_mode": f"v{__version__}_read_only",
        "environment": {
            "runtime": env_info.runtime,
            "distro": env_info.distro_name,
            "in_tmux": env_info.in_tmux,
            "tmux_available": env_info.tmux_available,
            "wake_lock_binary_detected": env_info.wake_lock_detected,
            "wake_lock_acquired": env_info.wake_lock_acquired,
            "wake_lock_detail": env_info.wake_lock_detail,
        },
        "safety_gates": {
            "configured_dry_run": config.dry_run,
            "effective_dry_run": True,
            "allow_provisional_moves": config.allow_provisional_moves,
            "provider_terms_cleared": config.provider_terms_cleared,
            "cloud_writes_enabled": False,
        },
        "credentials_configured": {
            "sonovault": bool(config.sonovault_api_key),
            "audiometa": bool(config.audiometa_api_key),
            "discogs": bool(config.discogs_token),
            "google_token_file_present": config.token_path.exists(),
            "google_client_secrets_present": config.client_secrets_path.exists(),
        },
        "database": {
            "integrity_ok": db_ok,
            "integrity_detail": db_msg,
            **inv_for_report,
        },
    }

    width = min(get_terminal_width(), 72)
    print("\n" + "=" * width)
    print(f"  MUSIC VAULT MANAGER v{__version__} — LOCAL DIAGNOSTIC STATUS")
    print("=" * width)
    print(f"  Runtime:        {env_info.distro_name} [{env_info.runtime}]")
    print(f"  Tmux session:   {'Active' if env_info.in_tmux else ('Installed (not active)' if env_info.tmux_available else 'Not installed')}")
    wl_acq = "Yes" if env_info.wake_lock_acquired is True else ("Failed" if env_info.wake_lock_acquired is False else "Not attempted in this process")
    print(f"  Wake-lock:      binary={'Detected' if env_info.wake_lock_detected else 'Absent'} | acquired={wl_acq}")
    print(f"  Safety gates:   DRY_RUN=True (enforced; .env={config.dry_run}) | Writes=DISABLED")
    print(f"                  PROVISIONAL_MOVES={'HELD' if not config.allow_provisional_moves else 'CONFIG_TRUE_OVERRIDDEN_BY_READONLY'}")
    print(f"                  PROVIDER_TERMS_CLEARED={config.provider_terms_cleared}")
    print("-" * width)
    print(f"  DB Integrity:   {'OK' if db_ok else 'FAILED (' + db_msg + ')'} (schema v{inv['schema_version']})")
    if inv.get("last_migration_backup"):
        print(f"  Migration bak:  {inv['last_migration_backup']}")
    print(f"  Total records:  {inv['total_records']}")
    print(f"    Live source:  {inv['live_source_tracks']} (ready artist+title: {inv['live_ready_identity']}, missing: {inv['live_missing_identity']})")
    if inv.get("destination_tracks", 0) or inv.get("overlapping_root_tracks", 0):
        print(
            f"    Vault dest:   {inv.get('destination_tracks', 0)} | "
            f"Unique union: {inv.get('unique_library_tracks', 0)} | "
            f"Overlaps: {inv.get('overlapping_root_tracks', 0)}"
        )
    print(f"    Quarantined:  {inv['quarantined_records']} (checkpoint-only: {inv['checkpoint_only_records']})")
    print(f"    Stale files:  {inv['stale_live_tracks']} | Unresolved conflicts: {inv['unresolved_conflicts']}")
    print(f"  Hydration:      {inv['hydration_status_counts'] or {'none': 0}}")
    print(f"  Bytes read:     {format_mib(inv['total_hydration_bytes'])}")
    print(
        f"  Research:       {inv['research_status_counts'] or {'none': 0}} "
        f"(eligible: {inv['eligible_for_research']}, incomplete: {inv.get('incomplete_research_tracks', 0)})"
    )
    if inv.get("active_provider_cooldowns"):
        cd_parts = [
            f"{p}:{info.get('remaining_cooldown_seconds', 0)}s"
            for p, info in inv["active_provider_cooldowns"].items()
        ]
        print(f"  Cooldowns:      {', '.join(cd_parts)}")
    if inv.get("last_scan"):
        ls = inv["last_scan"]
        src_disp = short_file_id(ls.get("source_folder_id", ""), verbose=verbose)
        print(f"  Last scan:      #{ls['scan_id']} [{ls['status']}] seen={ls['seen_count']} source={src_disp}")
    print("=" * width + "\n")

    secrets = config.known_secrets()
    if export_json:
        p = export_safe_json(export_json, report, secrets)
        print(f"[✓] Exported JSON status report to {p}")
    if export_csv:
        flat_row = {
            "version": __version__,
            "runtime": env_info.runtime,
            "db_integrity_ok": db_ok,
            "schema_version": inv["schema_version"],
            "total_records": inv["total_records"],
            "live_source_tracks": inv["live_source_tracks"],
            "destination_tracks": inv.get("destination_tracks", 0),
            "unique_library_tracks": inv.get("unique_library_tracks", 0),
            "overlapping_root_tracks": inv.get("overlapping_root_tracks", 0),
            "quarantined_records": inv["quarantined_records"],
            "live_ready_identity": inv["live_ready_identity"],
            "live_missing_identity": inv["live_missing_identity"],
            "eligible_for_research": inv["eligible_for_research"],
            "total_hydration_bytes": inv["total_hydration_bytes"],
        }
        p = export_safe_csv(export_csv, list(flat_row.keys()), [flat_row], secrets)
        print(f"[✓] Exported CSV status summary to {p}")

    return report


def run_backup(config: Config, db: Database, label: str = "manual") -> Optional[Path]:
    """Create a verified timestamped SQLite online backup without overwriting prior backups."""
    try:
        bak = db.create_verified_backup(label=label)
        print(f"[✓] Created and verified SQLite online backup: {bak.name}")
        print(f"    Location: {bak}")
        return bak
    except DatabaseMigrationError as exc:
        print(f"[✗] Backup failed: {config.redact(exc)}")
        return None


def run_scan(
    config: Config,
    db: Database,
    hydrate_after: bool = False,
    hydrate_limit: int = 10,
    hydrate_max_mib: float = 32.0,
    allow_full_download: bool = False,
    verbose: bool = False,
    drive_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Scan configured Google Drive source folder (read-only metadata list).
    Refreshes Drive parent/name/size independently of tags, repairs unchanged incomplete rows,
    and marks membership ONLY after full scan completion.
    """
    if drive_override is not None:
        drive = drive_override
    else:
        auth_mgr = GoogleAuthManager(config)
        creds = auth_mgr.get_credentials()
        if not creds:
            print("[✗] Google authentication is required to scan Drive.")
            return {"status": "auth_failed", "seen": 0}
        drive = DriveService(creds)

    source_id = config.source_folder_id
    src_disp = short_file_id(source_id, verbose=verbose)
    print(f"\nStarting read-only Drive inventory scan on source folder ({src_disp})...")

    with termux_wake_lock():
        result = scan_root(db, drive, source_id, "source", config.redact)
    if result["status"] != "completed":
        print(f"[!] Source scan {result['status']}: {result['error']}")
        return result
    inventory = db.get_inventory_summary()
    result["live_source_tracks"] = inventory["live_source_tracks"]
    result["quarantined_tracks"] = inventory["quarantined_records"]
    print(f"[✓] Source inventory completed: {result['seen']} distinct files")
    if hydrate_after:
        print(
            f"\n[--hydrate] Running bounded post-scan hydration "
            f"(limit={hydrate_limit}, budget={hydrate_max_mib:g} MiB)..."
        )
        hyd_sum = run_hydrate(
            config,
            db,
            limit=hydrate_limit,
            max_mib=hydrate_max_mib,
            allow_full_download=allow_full_download,
            verbose=verbose,
            drive_override=drive,
        )
        result["hydration"] = hyd_sum
    return result


def run_hydrate(
    config: Config,
    db: Database,
    limit: int = 10,
    max_mib: float = 32.0,
    max_file_mib: float = 2.0,
    allow_full_download: bool = False,
    use_sheet: bool = False,
    force_rehydrate: bool = False,
    verbose: bool = False,
    export_json: Optional[Path] = None,
    export_csv: Optional[Path] = None,
    drive_override: Optional[Any] = None,
    sheets_override: Optional[Any] = None,
) -> Any:
    """
    Bandwidth-aware audio tag & duration hydration for pending live tracks.
    Defaults: --limit 10, --max-mib 32.0, no full-file downloads unless opted in.
    """
    inv = db.get_inventory_summary()
    if inv["live_source_tracks"] == 0:
        print("\n[!] NO WORK PERFORMED: 0 live source tracks in database. Run 'musicvault scan' first.")
        return None

    queue_preview = db.get_live_tracks_for_hydration(
        limit=max(1, int(limit)),
        force_rehydrate=force_rehydrate,
        use_sheet_uninspected=use_sheet,
    )
    if not queue_preview:
        print(
            f"\n[i] NO WORK NEEDED: All {inv['live_source_tracks']} live tracks have completed or "
            "permanently unsupported hydration status."
        )
        return None

    if drive_override is not None:
        drive = drive_override
        creds = None
    else:
        auth_mgr = GoogleAuthManager(config)
        creds = auth_mgr.get_credentials()
        if not creds:
            print("[✗] Google authentication is required to read ranged Drive audio headers.")
            return None
        drive = DriveService(creds)

    sheet_identities = None
    if use_sheet:
        sh_svc = sheets_override or (SheetsService(creds) if creds else None)
        if sh_svc is not None:
            try:
                s_idx = sh_svc.load_verified_index(config.sheet_id)
                if s_idx.schema_valid and s_idx.verified_identities:
                    sheet_identities = s_idx.verified_identities
                    print(f"  [sheet] Loaded {len(sheet_identities)} exact-ID verified sheet identities.")
                elif not s_idx.schema_valid:
                    print(f"  [!] Sheet identity fallback skipped ({s_idx.schema_error}).")
            except Exception as exc:
                print(f"  [!] Sheet identity lookup skipped: {config.redact(exc)}")

    est_bytes = min(int(max_mib * 1024 * 1024), len(queue_preview) * 131072)
    print(
        f"\nStarting bounded metadata hydration: up to {len(queue_preview)} live tracks "
        f"(cap={max_mib:g} MiB, est. ranged transfer ~{format_mib(est_bytes)}, "
        f"full-download={'OPTED-IN' if allow_full_download else 'OFF'})..."
    )

    started = time.monotonic()

    def _on_progress(i: int, total: int, tr: Track, status: str, used_b: int) -> None:
        if i == 1 or i == total or i % 5 == 0:
            elapsed = time.monotonic() - started
            origin = tr.metadata.identity_origin or "-"
            print(
                f"  [{i}/{total}] {tr.name[:42]} -> {status} ({origin}) | "
                f"transferred={format_mib(used_b)} ({elapsed:.1f}s)"
            )

    with termux_wake_lock():
        summary = hydrate_live_inventory(
            db=db,
            drive_service=drive,
            limit=limit,
            max_mib=max_mib,
            max_file_ranged_mib=max_file_mib,
            allow_full_download=allow_full_download,
            sheet_identities=sheet_identities,
            force_rehydrate=force_rehydrate,
            secret_values=config.known_secrets(),
            progress_callback=_on_progress,
        )

    print("\n--- Hydration Batch Summary ---")
    print(f"  Attempted:                 {summary.attempted} (of {summary.eligible_pending} pending/incomplete live)")
    print(f"  Verified embedded tags:    {summary.hydrated_embedded} (+ {summary.preserved_same_version} preserved same-version)")
    print(f"  Exact-ID sheet identity:   {summary.hydrated_sheet_identity}")
    print(f"  Ambiguous filename hints:  {summary.hydrated_filename_ambiguous}")
    print(f"  Title-only (held):         {summary.title_only_unresolved}")
    print(f"  Tagless/unresolved:        {summary.unresolved_tagless}")
    print(f"  Failures (retryable/perm): {summary.retryable_failures} retryable / {summary.permanent_unsupported} unsupported")
    print(f"  Actual bytes transferred:  {format_mib(summary.bytes_transferred)} / {format_mib(summary.byte_budget_cap)}")
    if summary.paused_budget_exhausted:
        print("  [!] Paused cleanly upon reaching --max-mib byte budget. Re-run 'musicvault hydrate' to continue.")
    if summary.interrupted:
        print("  [!] Interrupted by user (Ctrl+C). Completed track checkpoints saved.")
    for err_line in summary.errors[:5]:
        print(f"  [issue] {config.redact(err_line)}")
    print()

    secrets = config.known_secrets()
    if export_json:
        export_safe_json(export_json, summary.__dict__, secrets)
        print(f"[✓] Exported hydration JSON summary to {export_json}")
    if export_csv:
        live_rows = [
            {
                "file_id": short_file_id(t.file_id, verbose=verbose),
                "name": t.name,
                "hydration_status": t.hydration_status,
                "hydration_method": t.hydration_method,
                "identity_origin": t.metadata.identity_origin,
                "identity_confidence": t.metadata.identity_confidence,
                "artist": t.metadata.artist,
                "title": t.metadata.title,
                "duration": t.metadata.duration,
                "isrc": t.metadata.isrc,
                "bpm": t.metadata.embedded_bpm,
                "key": t.metadata.embedded_key,
                "bytes": t.hydration_bytes,
            }
            for t in db.get_all_tracks(live_only=True)
        ]
        if live_rows:
            export_safe_csv(export_csv, list(live_rows[0].keys()), live_rows, secrets)
            print(f"[✓] Exported hydration CSV report to {export_csv}")

    return summary


def run_research(
    config: Config,
    db: Database,
    limit: int = 10,
    force_refresh: bool = False,
    include_title_only: bool = False,
    enable_wikidata: bool = True,
    verbose: bool = False,
    export_json: Optional[Path] = None,
    export_csv: Optional[Path] = None,
    providers_override: Optional[Dict[str, Any]] = None,
) -> Any:
    """
    Run resumable online metadata research for eligible live tracks with known identity.
    Never prints fake completion when 0 tracks were attempted.
    """
    started = time.monotonic()

    def _on_progress(i: int, total: int, tr: Track, status: str, cand_cnt: int) -> None:
        elapsed = time.monotonic() - started
        print(f"  [{i}/{total}] {tr.name[:44]} -> {status} ({cand_cnt} candidates, {elapsed:.1f}s)")

    with termux_wake_lock():
        summary = execute_research_batch(
            config=config,
            db=db,
            limit=limit,
            force_refresh=force_refresh,
            include_title_only=include_title_only,
            enable_wikidata_fallback=enable_wikidata,
            providers_override=providers_override,
            progress_callback=_on_progress,
        )

    print("\n--- Online Metadata Research Summary ---")
    print(
        f"  Live source inventory: {summary.live_total} "
        f"(quarantined excluded: {summary.quarantined_excluded}, stale excluded: {summary.stale_excluded})"
    )
    print(
        f"  Identity & queue:      researched_complete={summary.already_completed} | "
        f"deferred_retry={summary.deferred_retry_not_due} | "
        f"exhausted_cap={summary.exhausted_retry_limit}"
    )
    print(
        f"                         missing_identity={summary.deferred_missing_identity} | "
        f"title_only={summary.deferred_title_only}"
    )

    secrets = config.known_secrets()

    def _write_research_exports() -> None:
        if export_json:
            export_safe_json(export_json, summary.__dict__, secrets)
            print(f"[✓] Exported research JSON summary to {export_json}")
        if export_csv:
            rows_out = [
                {
                    "file_id": short_file_id(t.file_id, verbose=verbose),
                    "name": t.name,
                    "artist": t.metadata.artist,
                    "title": t.metadata.title,
                    "research_status": t.research_status,
                    "research_incomplete": t.research_incomplete,
                    "attempts": t.research_attempts,
                    "deferrals": t.research_deferrals,
                    "next_retry_utc": t.research_next_retry_utc,
                    "candidates_count": len(db.get_candidates(t.file_id)),
                }
                for t in db.get_all_tracks(live_only=True)
            ]
            if rows_out:
                export_safe_csv(export_csv, list(rows_out[0].keys()), rows_out, secrets)
                print(f"[✓] Exported research CSV report to {export_csv}")

    if summary.attempted == 0:
        if summary.paused_all_providers_unavailable:
            stop_reasons = []
            if summary.paused_provider_cooldown:
                stop_reasons.append("provider cooldown active")
            if summary.paused_provider_budget:
                stop_reasons.append("run request budget reached")
            reason_str = ", ".join(stop_reasons) or "all configured providers unavailable"
            print(
                f"  [!] PAUSED ({reason_str}): 0 tracks consumed attempts "
                f"(deferred without penalty={summary.deferred_without_attempt})."
            )
            if summary.next_retry_utc:
                print(f"  [i] Next retry window: {summary.next_retry_utc}")
        else:
            print(f"  [!] NO WORK PERFORMED: {config.redact(summary.no_work_reason)}")
        if summary.provider_cooldowns:
            for p_name, cd_utc in sorted(summary.provider_cooldowns.items()):
                print(f"  [cooldown] {p_name}: until {cd_utc}")
        for issue in summary.actionable_issues:
            print(f"  [!] Provider issue: {config.redact(issue)}")
        print()
        _write_research_exports()
        return summary

    print(
        f"  Attempted this batch:  {summary.attempted} (limit={limit}; "
        f"completed={summary.completed_tracks}, incomplete_retained={summary.incomplete_tracks})"
    )
    print(
        f"  Recording-verified:    {summary.matched_verified} "
        f"(with_genre={summary.matched_verified_with_genre}, identity_only_no_genre={summary.matched_verified_no_genre})"
    )
    print(f"  Review-only / partial: {summary.matched_review_only}")
    print(f"  Definitive no match:   {summary.no_match}")
    print(f"  Retryable failures:    {summary.failed_retryable}")
    if summary.unresolved_blocked:
        print(f"  Blocked / unresolved:  {summary.unresolved_blocked}")
    print(
        f"  Traffic diagnostics:   actual_http_requests={summary.total_actual_http_requests} | "
        f"cache_hits={summary.total_cache_hits}"
    )

    if summary.provider_telemetry:
        print("  Provider telemetry:")
        for p_name, stats in summary.provider_telemetry.items():
            skipped_tot = (
                stats.get("skipped_cooldown", 0)
                + stats.get("skipped_budget", 0)
                + stats.get("skipped_blocked", 0)
            )
            if stats.get("calls", 0) or stats.get("cache_hits", 0) or skipped_tot:
                print(
                    f"    - {p_name}: http_calls={stats.get('calls', 0)}, cache_hits={stats.get('cache_hits', 0)}, "
                    f"skipped={skipped_tot} (cd={stats.get('skipped_cooldown', 0)}/cap={stats.get('skipped_budget', 0)}/blk={stats.get('skipped_blocked', 0)}), "
                    f"ok={stats.get('ok', 0)}, rate_lim={stats.get('rate_limited', 0)}, "
                    f"auth_err={stats.get('auth_errors', 0)}, quota_err={stats.get('quota_exceeded', 0)}, "
                    f"err={stats.get('server_errors', 0) + stats.get('network_errors', 0) + stats.get('timeouts', 0)}"
                )

    if summary.provider_cooldowns:
        print("  Active provider cooldowns:")
        for p_name, cd_utc in sorted(summary.provider_cooldowns.items()):
            print(f"    - {p_name}: retry after {cd_utc}")
    if summary.paused_provider_budget:
        print("  [!] Stopped early: provider per-run request cap reached (unqueried tracks preserved).")
    if summary.paused_provider_cooldown:
        print("  [!] Stopped early: eligible providers entered cooldown (unqueried tracks preserved).")
    if summary.next_retry_utc and (summary.incomplete_tracks > 0 or summary.paused_provider_cooldown):
        print(f"  [i] Earliest scheduled retry UTC: {summary.next_retry_utc}")
    for issue in summary.actionable_issues:
        print(f"  [!] Provider issue: {config.redact(issue)}")
    if summary.interrupted:
        print("  [!] Interrupted by user (Ctrl+C). Completed per-track checkpoints saved.")
    print()

    _write_research_exports()

    return summary


def run_recover_research(
    config: Config,
    db: Database,
    apply: bool = False,
    create_backup: bool = False,
    backup_file: Optional[Path] = None,
    verbose: bool = False,
    wide: bool = False,
    export_json: Optional[Path] = None,
    export_csv: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Selective dry-run-first research recovery for live, non-quarantined, current-content tracks
    stranded by transient/cooldown/budget provider failures.
    Never runs automatically; requires --apply plus a verified SQLite backup to mutate.
    """
    disabled_raw = {
        x.strip().lower()
        for x in (config.get("DISABLED_RESEARCH_PROVIDERS", "") or "").split(",")
        if x.strip()
    }
    if not config.get_bool("HDRR_ENABLED", True):
        disabled_raw.add("hdrr")
    configured_provs = {"musicbrainz", "hdrr"} - disabled_raw
    if config.sonovault_api_key and "sonovault" not in disabled_raw:
        configured_provs.add("sonovault")
    if config.audiometa_api_key and "audiometa" not in disabled_raw:
        configured_provs.add("audiometa")
    if config.discogs_token and "discogs" not in disabled_raw:
        configured_provs.add("discogs")

    try:
        report = db.inspect_or_apply_research_recovery(
            configured_providers=configured_provs,
            apply=apply,
            verified_backup_path=backup_file,
            create_backup=create_backup,
        )
    except DatabaseMigrationError as exc:
        err_clean = config.redact(exc)
        print(f"\n[✗] Selective recovery aborted safely: {err_clean}\n")
        return {"mode": "error", "error": err_clean}

    counts = report["counts"]
    mode_banner = (
        "APPLIED TRANSACTIONALLY" if report["mode"] == "applied" else "DRY-RUN PREVIEW (0 DB mutations)"
    )
    print(f"\n=== SELECTIVE RESEARCH RECOVERY — {mode_banner} ===")
    if report.get("verified_backup"):
        print(f"  Verified backup:       {report['verified_backup']}")
    print(f"  Total records checked: {counts['total_records_inspected']}")
    print(
        f"  Excluded safely:       quarantined/non-live={counts['excluded_quarantined_or_nonlive']} | "
        f"permanent_unsupported={counts['excluded_permanent_unsupported']} | "
        f"stale={counts['excluded_stale_or_version_mismatch']} | "
        f"missing_identity={counts['excluded_missing_identity']}"
    )
    print(f"  Already in queue:      {counts['already_queued_or_recovered']}")
    print(f"  Cleanly completed:     {counts['clean_completed_no_action']}")
    print(f"  Recoverable tracks:    {counts['recoverable_total']} (applied={counts['applied_count']})")
    for r_key, r_cnt in sorted(report["recoverable_reasons"].items()):
        print(f"    - {r_key}: {r_cnt}")

    print(f"  Ambiguous (NOT reset): {counts['ambiguous_total']}")
    for a_key, a_cnt in sorted(report["ambiguous_reasons"].items()):
        print(f"    - {a_key}: {a_cnt}")

    if report["active_provider_cooldowns"]:
        print("  Active provider cooldowns respected:")
        for p_fam, p_info in sorted(report["active_provider_cooldowns"].items()):
            print(f"    - {p_fam}: until {p_info.get('cooldown_until_utc', '')} ({p_info.get('remaining_cooldown_seconds', 0)}s)")

    sample_rows = [
        {
            "file_id": short_file_id(it["file_id"], verbose=verbose),
            "name": it["name"],
            "prior": f"{it['prior_status']} (att={it['prior_attempts']})",
            "cands": str(it["preserved_candidates"]),
            "failed": ",".join(it["failed_providers"]),
            "reason": it["reason"],
        }
        for it in report["recoverable_tracks"][:20]
    ]
    if sample_rows:
        print("\nRecoverable Track Sample (up to 20):")
        cols = [
            ("file_id", "File ID", 15 if not verbose else 35),
            ("name", "Track", 32),
            ("prior", "Prior State", 18),
            ("cands", "Cands", 6),
            ("failed", "Failed Provs", 20),
            ("reason", "Reason", 34),
        ]
        print(render_responsive_records(sample_rows, cols, force_wide=wide))

    if not apply and counts["recoverable_total"] > 0:
        print(
            "\n  [i] Dry-run complete. To apply selectively after creating a fresh verified backup:\n"
            "      musicvault recover-research --apply --create-backup\n"
        )
    elif apply:
        print(f"\n  [✓] Recovery committed ({counts['applied_count']} track(s) re-queued; candidates & hydration preserved).\n")
    else:
        print("\n  [i] No demonstrably incomplete tracks require recovery.\n")

    # Mask Drive IDs by default in exported artifacts unless --verbose is explicitly passed
    masked_report = {
        **report,
        "recoverable_tracks": [
            {**it, "file_id": short_file_id(it["file_id"], verbose=verbose)}
            for it in report["recoverable_tracks"]
        ],
        "ambiguous_tracks": [
            {**it, "file_id": short_file_id(it["file_id"], verbose=verbose)}
            for it in report["ambiguous_tracks"]
        ],
    }
    secrets = config.known_secrets()
    if export_json:
        export_safe_json(export_json, masked_report, secrets)
        print(f"[✓] Exported recovery JSON report to {export_json}")
    if export_csv:
        csv_items: List[Dict[str, Any]] = []
        for it in masked_report["recoverable_tracks"]:
            csv_items.append(
                {
                    "category": "recoverable",
                    "file_id": it["file_id"],
                    "name": it["name"],
                    "status": it["prior_status"],
                    "attempts": it["prior_attempts"],
                    "preserved_candidates": it["preserved_candidates"],
                    "providers": ",".join(it["failed_providers"]),
                    "next_retry_utc": it["next_retry_utc"],
                    "reason": it["reason"],
                }
            )
        for it in masked_report["ambiguous_tracks"]:
            csv_items.append(
                {
                    "category": "ambiguous_not_reset",
                    "file_id": it["file_id"],
                    "name": it["name"],
                    "status": it["research_status"],
                    "attempts": it["attempts"],
                    "preserved_candidates": "",
                    "providers": ",".join(it.get("blocked_providers") or it.get("unqueried_configured_providers") or []),
                    "next_retry_utc": "",
                    "reason": it["reason"],
                }
            )
        if csv_items:
            export_safe_csv(export_csv, list(csv_items[0].keys()), csv_items, secrets)
            print(f"[✓] Exported recovery CSV report to {export_csv}")

    return masked_report


def run_preview(
    config: Config,
    db: Database,
    limit: int = 25,
    wide: bool = False,
    verbose: bool = False,
    export_json: Optional[Path] = None,
    export_csv: Optional[Path] = None,
    drive_override: Optional[Any] = None,
    sheets_override: Optional[Any] = None,
) -> Any:
    """
    Real read-only Google Sheets + Google Drive organisation preview.
    Forces dry-run (0 authorized, 0 executed, 0 cloud writes) regardless of config.
    """
    inv = db.get_inventory_summary()
    live_tracks = db.get_all_tracks(live_only=True)
    if not live_tracks:
        print("\n[!] No live source tracks in database to preview. Run 'musicvault scan' first.\n")
        return None

    selected_tracks = live_tracks[:limit] if (limit and limit > 0) else live_tracks

    if sheets_override is not None and drive_override is not None:
        sh_svc = sheets_override
        dr_svc = drive_override
    else:
        auth_mgr = GoogleAuthManager(config)
        creds = auth_mgr.get_credentials()
        if not creds:
            print("[✗] Google authentication is required for live Sheets/Drive preview.")
            return None
        sh_svc = sheets_override or SheetsService(creds)
        dr_svc = drive_override or DriveService(creds)

    try:
        sheet_index = sh_svc.load_verified_index(config.sheet_id)
    except Exception as exc:
        print(f"[✗] Unable to read Google Sheet 'Tracks' tab (read-only): {config.redact(exc)}")
        return None

    vault_folders: Optional[Dict[str, List[str]]] = None
    try:
        vault_folders = dr_svc.get_children_folders(config.vault_folder_id)
    except Exception as exc:
        print(f"[!] Warning: Could not inspect Vault destination folders ({config.redact(exc)}); folder checks marked provisional.")

    sheet_artist_rules = []
    if hasattr(sh_svc, "load_artist_rules_tab"):
        try:
            sheet_artist_rules, ar_warns = sh_svc.load_artist_rules_tab(config.sheet_id)
            for w in ar_warns:
                print(f"[!] Artist_Rules sheet warning: {w}")
        except Exception:
            sheet_artist_rules = []
    active_artist_rules = load_artist_rules(db=db, config=config, sheet_rules=sheet_artist_rules)

    cands_by_id = {t.file_id: db.get_candidates(t.file_id) for t in selected_tracks}
    preview = evaluate_live_preview(
        live_tracks=selected_tracks,
        candidates_by_id=cands_by_id,
        sheet_index=sheet_index,
        source_folder_id=config.source_folder_id,
        vault_folder_id=config.vault_folder_id,
        vault_folders=vault_folders,
        save_medium=config.save_medium,
        provider_terms_cleared=config.provider_terms_cleared,
        quarantined_count=inv["quarantined_records"],
        artist_rules=active_artist_rules,
    )

    print(f"\n=== LIVE READ-ONLY ORGANISATION PREVIEW (v{__version__}) ===")
    if not preview.sheet_schema_valid:
        print(f"[✗] SHEET SCHEMA INVALID — ALL TRACKS HELD: {preview.sheet_schema_error}")

    display_records = [
        {
            "row": str(r.row_num) if r.row_num is not None else "-",
            "file_id": short_file_id(r.file_id, verbose=verbose),
            "track": r.track_name,
            "existing_g": r.existing_values.get("genre", ""),
            "destination": r.destination,
            "folder_action": r.folder_action,
            "reason": r.reason,
            "confidence": r.routing_confidence,
            "eligible": str(r.eligible),
            "provisional": str(r.provisional),
            "authorized": str(r.move_authorized),
            "star": r.star,
        }
        for r in preview.rows
    ]
    cols = [
        ("row", "Row", 6),
        ("file_id", "File ID", 15 if not verbose else 35),
        ("track", "Track", 32),
        ("existing_g", "Sheet Genre", 13),
        ("destination", "Parent Dest", 16),
        ("reason", "Reason", 28),
        ("confidence", "Confidence", 18),
        ("eligible", "Elig", 6),
        ("provisional", "Prov", 6),
        ("authorized", "Auth", 6),
    ]
    print(render_responsive_records(display_records, cols, force_wide=wide))
    print(
        f"\nEvaluated: {preview.evaluated_count} of {preview.total_live_tracks} live tracks "
        f"(quarantined excluded: {preview.quarantined_excluded}) | "
        f"Sheet matched: {preview.matched_sheet_rows}, unindexed draft: {preview.unindexed_draft_only}, "
        f"dup-ID holds: {preview.duplicate_sheet_id_holds}, lock-error holds: {preview.malformed_lock_holds}"
    )
    print(
        f"Eligible: {preview.eligible_count} (provisional: {preview.provisional_count}) | "
        f"Move-Authorized: {preview.authorized_count} | Executable: {preview.executable_count} | "
        f"FORCED_DRY_RUN: True (zero Drive/Sheet writes in v{__version__})\n"
    )

    secrets = config.known_secrets()
    if export_json:
        payload = {
            "summary": {k: v for k, v in preview.__dict__.items() if k != "rows"},
            "rows": [
                {
                    **r.__dict__,
                    "file_id": r.file_id if verbose else short_file_id(r.file_id, verbose=False),
                }
                for r in preview.rows
            ],
        }
        export_safe_json(export_json, payload, secrets)
        print(f"[✓] Exported live preview JSON report to {export_json}")
    if export_csv:
        csv_rows = [
            {
                "row": r.row_num if r.row_num is not None else "",
                "file_id": r.file_id if verbose else short_file_id(r.file_id, verbose=False),
                "track_name": r.track_name,
                "existing_genre": r.existing_values.get("genre", ""),
                "existing_subgenre": r.existing_values.get("subgenre", ""),
                "existing_bpm": r.existing_values.get("bpm", ""),
                "existing_key": r.existing_values.get("key", ""),
                "proposed_genre": r.proposed_values.get("genre", ""),
                "proposed_bpm": r.proposed_values.get("bpm", ""),
                "proposed_key": r.proposed_values.get("key", ""),
                "destination": r.destination,
                "folder_action": r.folder_action,
                "reason": r.reason,
                "routing_confidence": r.routing_confidence,
                "eligible": r.eligible,
                "provisional": r.provisional,
                "move_authorized": r.move_authorized,
                "executable": r.executable,
                "star": r.star,
                "evidence_summary": r.evidence_summary,
            }
            for r in preview.rows
        ]
        if csv_rows:
            export_safe_csv(export_csv, list(csv_rows[0].keys()), csv_rows, secrets)
            print(f"[✓] Exported live preview CSV report to {export_csv}")

    return preview


def run_benchmark(
    config: Config,
    db: Optional[Database] = None,
    sample_size: int = 10,
    checkpoint_path: Optional[Path] = None,
    expected_rows_path: Optional[Path] = None,
    wide: bool = False,
    verbose: bool = False,
) -> Any:
    """
    Execute isolated offline fixture regression benchmark (never touches or imports into live DB).
    """
    print(f"\n=== OFFLINE FIXTURE BENCHMARK ({sample_size} TRACKS — ISOLATED DB) ===")
    res = execute_isolated_benchmark(
        config=config,
        sample_size=sample_size,
        checkpoint_path=checkpoint_path,
        expected_rows_path=expected_rows_path,
    )

    records = [
        {
            "row": str(o.row_num) if o.row_num is not None else "-",
            "file_id": short_file_id(o.file_id, verbose=verbose),
            "track": o.track_name,
            "expected": o.expected_destination or "(HOLD)",
            "actual": o.actual_destination or "(HOLD)",
            "reason": o.actual_reason,
            "eligible": str(o.eligible),
            "auth": str(o.move_authorized),
            "check": "PASS" if o.passed is True else ("FAIL" if o.passed is False else "NO_FIXTURE"),
        }
        for o in res.outcomes
    ]
    cols = [
        ("row", "Row", 6),
        ("file_id", "File ID", 15 if not verbose else 35),
        ("track", "Track", 34),
        ("expected", "Expected", 18),
        ("actual", "Actual", 14),
        ("reason", "Reason", 28),
        ("eligible", "Elig", 6),
        ("auth", "Auth", 6),
        ("check", "Check", 10),
    ]
    print(render_responsive_records(records, cols, force_wide=wide))
    print(f"\nBenchmark Status: {res.status}")
    print(f"  {res.notes}")
    print(
        f"  Ground-truth rows evaluated: {res.evaluated_with_ground_truth}/{res.loaded_tracks} | "
        f"Passed: {res.passed_count} | Failed: {res.failed_count} | Missing fixture rows: {res.missing_expected_rows}"
    )
    print(
        f"  Eligible: {res.eligible_count} | Held: {res.held_count} | "
        f"Move-Authorized: {res.authorized_count} | Live DB untouched.\n"
    )
    for o in res.outcomes:
        if o.passed is False:
            print(f"  [FAIL] {o.track_name}: {o.failure_detail}")
    return res


def run_artist_rules(
    config: Config,
    db: Database,
    learn: bool = False,
    approve_id: str = "",
    reject_id: str = "",
    reason: str = "",
    sheet_snapshot: Optional[Path] = None,
    export_sheet_csv: Optional[Path] = None,
    export_json: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Inspect configurable `Artist_Rules`, export the `Artist_Rules` Google Sheets tab template/rows,
    learn `pending_approval` suggestions from manual corrections, or explicitly approve/reject a suggestion.
    """
    import json as _json
    from ..services.sheets import normalize_tracks_row, resolve_tracks_headers

    db._ensure_additive_v3_extensions()
    ensure_default_artist_rules(db)

    approved_rule = None
    if approve_id.strip():
        approved_rule = approve_artist_rule_suggestion(db, approve_id.strip(), actor="cli_user")
        if approved_rule:
            print(f"[✓] Approved artist rule suggestion '{approve_id}' -> active rule '{approved_rule.rule_id}' ({approved_rule.artist_name})")
        else:
            print(f"[!] Suggestion '{approve_id}' not found.")

    rejected_info = None
    if reject_id.strip():
        rejected_info = reject_artist_rule_suggestion(
            db, reject_id.strip(), actor="cli_user", reason=reason.strip()
        )
        if rejected_info:
            print(
                f"[✓] Rejected suggestion '{reject_id}' ({rejected_info['artist_name']}); "
                "retained in artist_rule_suggestions as 'rejected_manual_review' (enabled=False)."
            )
        else:
            print(f"[!] Suggestion '{reject_id}' not found.")

    learned = []
    if learn:
        canon_rows: List[List[str]] = []
        if sheet_snapshot and sheet_snapshot.is_file():
            snap_data = _json.loads(sheet_snapshot.read_text(encoding="utf-8"))
            raw_t_rows = (
                snap_data.get("tabs", {}).get("Tracks", {}).get("rows")
                or snap_data.get("rows")
                or []
            )
            if raw_t_rows:
                idx = resolve_tracks_headers(raw_t_rows[0])
                if idx.schema_valid:
                    canon_rows = [normalize_tracks_row(r, idx) for r in raw_t_rows[1:] if any(str(x or "").strip() for x in r)]
        elif config.sheet_id:
            try:
                creds = GoogleAuthManager(config).get_credentials()
                if creds:
                    sh = SheetsService(creds)
                    s_idx = sh.load_verified_index(config.sheet_id)
                    if s_idx.schema_valid:
                        canon_rows = [row for _, row in s_idx.unique_rows_by_id.values()]
            except Exception:
                canon_rows = []
        learned = learn_artist_rule_suggestions(db, sheet_rows=canon_rows or None)
    rules = load_artist_rules(db=db, config=config, active_only=False)

    with db._get_connection() as conn:
        pending_sugs = [
            dict(r)
            for r in conn.execute(
                "SELECT suggestion_id, artist_name, pattern_type, evidence_count, status, updated_utc FROM artist_rule_suggestions ORDER BY updated_utc DESC"
            ).fetchall()
        ]
        audit_entries = [
            dict(r)
            for r in conn.execute(
                "SELECT id, rule_id, action, actor, notes, created_utc FROM artist_rules_audit ORDER BY id DESC LIMIT 20"
            ).fetchall()
        ]

    print(f"\n=== ARTIST CLASSIFICATION RULES ({len(rules)} configured) ===")
    for r in rules:
        print(
            f"  [{r.rule_id}] {r.artist_name} | enabled={r.enabled} | status={r.approval_status}/{r.verification_status} | "
            f"preferred={r.preferred} | discouraged={r.discouraged} | blocked={r.blocked}"
        )
    if pending_sugs:
        print(f"\nPending / Historical Rule Suggestions ({len(pending_sugs)}):")
        for s in pending_sugs[:10]:
            print(f"  [{s['suggestion_id']}] {s['artist_name']} ({s['status']}, evidence={s['evidence_count']})")

    secrets = config.known_secrets()
    if export_sheet_csv:
        rows_dicts = [
            dict(zip(ARTIST_RULES_HEADERS, artist_rule_to_sheet_row(r)))
            for r in rules
        ]
        export_safe_csv(export_sheet_csv, ARTIST_RULES_HEADERS, rows_dicts, secrets)
        print(f"[✓] Exported Artist_Rules Google Sheets tab CSV to {export_sheet_csv}")

    payload = {
        "rules": [
            {
                "rule_id": r.rule_id,
                "artist_name": r.artist_name,
                "enabled": r.enabled,
                "approval_status": r.approval_status,
                "verification_status": r.verification_status,
                "preferred": r.preferred,
                "discouraged": r.discouraged,
                "blocked": r.blocked,
                "collab_policy": r.collab_policy,
                "remix_priority": r.remix_priority,
            }
            for r in rules
        ],
        "learned_now": learned,
        "suggestions": pending_sugs,
        "recent_audit": audit_entries,
        "approved_rule_id": approved_rule.rule_id if approved_rule else "",
        "rejected_suggestion": rejected_info,
    }
    if export_json:
        export_safe_json(export_json, payload, secrets)
        print(f"[✓] Exported Artist_Rules JSON report to {export_json}")
    return payload


def run_sheets_sync(
    config: Config,
    db: Database,
    export_json: Optional[Path] = None,
    export_csv: Optional[Path] = None,
    apply_artist_rules: bool = False,
    apply_tracks: bool = False,
    approved_preview_path: Optional[Path] = None,
    confirm_sha256: str = "",
    rollback_manifest_id: str = "",
    accept_manual_edit_overwrite: bool = False,
    verbose: bool = False,
    max_row_updates: int = 25,
    file_ids: Optional[List[str]] = None,
    writable_fields: Optional[List[str]] = None,
    catalogue_only: bool = False,
    sheets_override: Optional[Any] = None,
    controlled_sheets_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Controlled Google Sheets workflow:
    - Default (no `--apply-*`): generates complete before-and-after write preview (ZERO cloud writes).
    - `--apply-artist-rules`: syncs approved `Artist_Rules` tab with pre-write backup & rollback manifest.
    - `--apply-tracks`: requires `--approved-preview` + matching `--confirm-sha256` + pre-flight drift check.
    - `--rollback-manifest`: deterministically restores pre-write cell values from `rollback_manifests`.
    - Physical Google Drive operations remain 100% forced dry-run.
    """
    import json as _json
    from ..services.sheets import _col_letter, validate_and_index_tracks_sheet

    db._ensure_additive_v3_extensions()
    ensure_default_artist_rules(db)
    secrets = config.known_secrets()

    if sheets_override is not None and controlled_sheets_override is not None:
        ro_sh = sheets_override
        ctrl_sh = controlled_sheets_override
    else:
        creds = GoogleAuthManager(config).get_credentials()
        if not creds:
            raise RuntimeError("Google authentication is required for Google Sheets preview/sync.")
        ro_sh = sheets_override or SheetsService(creds)
        ctrl_sh = controlled_sheets_override or ControlledSheetsService(creds)

    if rollback_manifest_id.strip():
        res = rollback_sheets_manifest(
            config,
            db,
            ctrl_sh,
            rollback_manifest_id.strip(),
            allow_manual_edit_overwrite=accept_manual_edit_overwrite,
        )
        print(f"[✓] Rolled back Google Sheets manifest '{rollback_manifest_id}': {res}")
        return res

    result_out: Dict[str, Any] = {}
    if apply_artist_rules:
        ar_res = sync_artist_rules_to_sheet(config, db, ctrl_sh)
        result_out["artist_rules_sync"] = ar_res
        print(
            f"[✓] Synced '{ar_res['tab_name']}' tab ({ar_res['rules_written']} approved rule(s); "
            f"manifest={ar_res['manifest_id']}, backup={ar_res['backup_file']})"
        )

    if apply_tracks:
        if not approved_preview_path or not approved_preview_path.is_file():
            raise RuntimeError("--apply-tracks requires an existing --approved-preview JSON file.")
        if not confirm_sha256.strip():
            raise RuntimeError("--apply-tracks requires --confirm-sha256 matching preview_sha256.")
        preview_loaded = _json.loads(approved_preview_path.read_text(encoding="utf-8"))
        tr_res = execute_approved_tracks_writes(
            config,
            db,
            ctrl_sh,
            preview_loaded,
            confirm_sha256.strip(),
            max_row_updates=max_row_updates,
        )
        result_out["tracks_write"] = tr_res
        print(
            f"[✓] Executed approved Tracks write: {tr_res['rows_updated']} row(s), "
            f"{tr_res['cells_updated']} cell(s) updated (manifest={tr_res['manifest_id']})"
        )
        return result_out

    # Generate complete read-only before-and-after write preview
    header_row = ro_sh.fetch_header_row(config.sheet_id, "Tracks!1:1")
    last_col = _col_letter(max(27, len(header_row)))
    raw_data_rows = ro_sh.fetch_master_rows(config.sheet_id, f"Tracks!A2:{last_col}")
    sheet_index = validate_and_index_tracks_sheet(header_row, raw_data_rows)
    raw_by_num = {
        idx + 2: [str(c) if c is not None else "" for c in r]
        for idx, r in enumerate(raw_data_rows)
    }
    sheet_ar, _ = ro_sh.load_artist_rules_tab(config.sheet_id)
    merged_rules = load_artist_rules(db=db, config=config, sheet_rules=sheet_ar, active_only=False)

    preview = build_tracks_write_preview(
        db=db,
        config=config,
        sheet_index=sheet_index,
        artist_rules=merged_rules,
        raw_rows_by_num=raw_by_num,
        max_row_updates=max_row_updates,
        file_ids=file_ids,
        writable_fields=writable_fields,
        catalogue_only=catalogue_only,
    )
    result_out["preview"] = preview
    sm = preview["summary"]
    print(f"\n=== CONTROLLED GOOGLE SHEETS WRITE PREVIEW (v{__version__}) ===")
    print(f"  Preview SHA-256:            {preview['preview_sha256']}")
    print(f"  Eligible Tracks row writes: {sm['eligible_row_updates']} row(s) ({sm.get('eligible_field_updates', 0)} core field(s), {sm['eligible_cell_writes']} total cell(s))")
    print(f"  Planned by this pilot:      {sm.get('planned_row_updates', 0)} row(s) ({sm.get('planned_cell_writes', 0)} cell(s)); max per run {preview.get('max_row_updates')}")
    if preview.get("truncated_by_limit"):
        print(f"  Deferred by row limit:      {sm.get('rows_deferred_by_limit', 0)} row(s) remain for a later approved batch")
    selection = preview.get("selection") or {}
    if selection.get("mode") == "file_id":
        print(
            f"  Scoped selection:           requested={len(selection.get('requested_file_ids') or [])} "
            f"matched={len(selection.get('matched_file_ids') or [])} "
            f"missing={len(selection.get('missing_from_sheet') or [])} "
            f"held={len(selection.get('held_quarantined_or_stale') or [])} "
            f"no_change={len(selection.get('no_change') or [])}"
        )
    print(
        f"  Pilot scope:                fields={','.join(preview.get('pilot_fields') or [])} "
        f"catalogue_only={'YES' if preview.get('catalogue_only') else 'NO'}"
    )
    if sm.get("stale_acoustic_candidates_skipped"):
        print(f"  Stale acoustic evidence:    {sm['stale_acoustic_candidates_skipped']} candidate(s) excluded (run acoustic-audit / targeted reanalysis)")
    print(f"  Protected locked fields:    {sm.get('locked_fields_protected', 0)} | Protected existing values: {sm.get('existing_values_protected', 0)}")
    print(f"  Held by TERMS_HOLD:         {sm.get('terms_held_field_candidates_count', 0)} | Discrepancies held: {sm.get('discrepancy_flags_held', 0)}")
    print("  Physical Drive Operations:  FORCED DRY-RUN (0 moves, 0 renames, 0 folder edits)\n")

    if export_json:
        export_safe_json(export_json, preview, secrets)
        print(f"[✓] Exported complete before-and-after write preview JSON to {export_json}")
    if export_csv:
        flat_rows: List[Dict[str, Any]] = []
        for r_up in preview["proposed_row_updates"]:
            for fc in r_up["field_changes"]:
                flat_rows.append({
                    "row_num": r_up["row_num"],
                    "file_id": r_up["file_id"] if verbose else short_file_id(r_up["file_id"], verbose=False),
                    "track_name": r_up["track_name"],
                    "field": fc["field"],
                    "range": fc["range"],
                    "before": fc["before"],
                    "after": fc["after"],
                    "confidence": fc["confidence"],
                    "decision_state": fc["decision_state"],
                    "provenance": ",".join(fc["provenance"]),
                    "reason": fc["reason"],
                })
        if flat_rows:
            export_safe_csv(export_csv, list(flat_rows[0].keys()), flat_rows, secrets)
        else:
            export_safe_csv(
                export_csv,
                ["row_num", "file_id", "track_name", "field", "range", "before", "after", "confidence", "decision_state", "provenance", "reason"],
                [],
                secrets,
            )
        print(f"[✓] Exported Tracks write-preview CSV to {export_csv}")
    return result_out


def run_replay_research(
    config: Config,
    db: Database,
    apply: bool = False,
    offline: bool = True,
    scope: str = "all",
    limit: int = 0,
    batch_size: int = 100,
    file_ids: Optional[List[str]] = None,
    resume: bool = False,
    run_id: str = "",
    create_backup: bool = False,
    backup_file: Optional[Path] = None,
    sheet_snapshot: Optional[Path] = None,
    include_disabled_stored_comparison: bool = False,
    verbose: bool = False,
    export_json: Optional[Path] = None,
    export_csv: Optional[Path] = None,
    export_review_csv: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Offline cached research recovery & deterministic proposal/coverage replay (dry-run by default).
    Zero outbound provider HTTP calls and zero audio downloads (`network_requests == 0`).
    """
    try:
        payload = execute_offline_research_replay(
            config=config,
            db=db,
            apply=apply,
            offline=offline,
            scope=scope,
            limit=limit,
            batch_size=batch_size,
            file_ids=file_ids,
            resume=resume,
            run_id=run_id,
            create_backup=create_backup,
            verified_backup_path=backup_file,
            sheet_snapshot=sheet_snapshot,
            include_disabled_stored_comparison=include_disabled_stored_comparison,
        )
    except (DatabaseMigrationError, ValueError, RuntimeError) as exc:
        err_clean = config.redact(exc)
        print(f"\n[✗] Offline research replay aborted safely: {err_clean}\n")
        return {"mode": "error", "error": err_clean}

    rs = payload["replay_summary"]
    st = rs.get("stats", {})
    q_cnt = rs.get("review_queue_counts", {})
    mode_lbl = "APPLIED TRANSACTIONALLY" if not rs["dry_run"] else "DRY-RUN PREVIEW (0 DB mutations)"

    print(f"\n=== OFFLINE CACHED RESEARCH REPLAY — {mode_lbl} ===")
    print(f"  Run ID:                 {rs['run_id']} [scope={rs['scope']}, offline={rs['offline']}]")
    if rs.get("verified_backup"):
        print(f"  Verified SQLite backup: {rs['verified_backup']}")
    print(
        f"  Network safety:         http_requests={rs['network_requests']} | "
        f"audio_bytes_downloaded={rs['audio_bytes_downloaded']} | "
        f"live_sheet_writes={rs['live_sheet_writes_performed']} | "
        f"live_drive_ops={rs['live_drive_operations_performed']}"
    )
    print(
        f"  Tracks evaluated:       {rs['selected_tracks']} "
        f"(processed={st.get('tracks_processed', 0)}, resumed={rs['resumed_already_completed']}, "
        f"isolated_errors={rs['isolated_failures_count']})"
    )
    print(
        f"  Cached recovery gains:  hdrr_recovered={st.get('tracks_recovered_from_hdrr_cache', 0)} | "
        f"mb_recovered={st.get('tracks_recovered_from_musicbrainz_cache', 0)} | "
        f"wikidata_recovered={st.get('tracks_recovered_from_wikidata_cache', 0)} | "
        f"cross_isrc={st.get('cross_candidate_isrc_confirmations', 0)}"
    )
    print(
        f"  Candidate merges:       updated_tracks={st.get('tracks_candidates_updated', 0)} | "
        f"already_up_to_date={st.get('tracks_already_up_to_date', 0)}"
    )
    print(
        f"  Review queues:          ambiguous={q_cnt.get('ambiguous_matches', 0)} | "
        f"insufficient={q_cnt.get('insufficient_evidence', 0)} | "
        f"terms_holds={q_cnt.get('terms_holds', 0)} | "
        f"artist_conflicts={q_cnt.get('artist_conflicts', 0)}"
    )
    if "proposed_sheets_write_preview" in payload:
        sp = payload["proposed_sheets_write_preview"]
        sm = sp["summary"]
        print(
            f"  Proposed Sheets diff:   eligible_rows={sm.get('eligible_row_updates', 0)} "
            f"(fields={sm.get('eligible_field_updates', 0)}, cells={sm.get('eligible_cell_writes', 0)}, "
            f"terms_held={sp.get('terms_held_candidates_count', 0)}, sha256={sp['preview_sha256'][:16]}...)"
        )
    print()

    # Mask file IDs in exported queues unless --verbose is passed
    def _mask_queues(queues_dict: Dict[str, List[Dict[str, Any]]]) -> Dict[str, List[Dict[str, Any]]]:
        if verbose:
            return queues_dict
        return {
            q_name: [{**item, "file_id": short_file_id(item["file_id"], verbose=False)} for item in items]
            for q_name, items in queues_dict.items()
        }

    export_payload = {
        **payload,
        "review_queues": _mask_queues(payload["review_queues"]),
    }
    secrets = config.known_secrets()
    if export_json:
        export_safe_json(export_json, export_payload, secrets)
        print(f"[✓] Exported offline replay JSON report to {export_json}")
    if export_csv:
        csv_rows = []
        for field_name, delta in payload["field_by_field_comparison"].items():
            b_bd = delta["before_breakdown"]
            a_bd = delta["after_breakdown"]
            csv_rows.append({
                "field": field_name,
                "before_existing_locked": b_bd.get("existing_locked", 0),
                "after_existing_locked": a_bd.get("existing_locked", 0),
                "before_existing_preserved": b_bd.get("existing_preserved", 0),
                "after_existing_preserved": a_bd.get("existing_preserved", 0),
                "before_newly_eligible_fills": b_bd.get("newly_eligible_fills", 0),
                "after_newly_eligible_fills": a_bd.get("newly_eligible_fills", 0),
                "before_newly_eligible_upgrades": b_bd.get("newly_eligible_upgrades", 0),
                "after_newly_eligible_upgrades": a_bd.get("newly_eligible_upgrades", 0),
                "before_terms_holds": b_bd.get("terms_holds", 0),
                "after_terms_holds": a_bd.get("terms_holds", 0),
                "before_mapping_holds": b_bd.get("mapping_holds", 0),
                "after_mapping_holds": a_bd.get("mapping_holds", 0),
                "before_conflicts": b_bd.get("conflicts", 0),
                "after_conflicts": a_bd.get("conflicts", 0),
                "before_candidate_only": b_bd.get("candidate_only", 0),
                "after_candidate_only": a_bd.get("candidate_only", 0),
                "before_missing": b_bd.get("missing", 0),
                "after_missing": a_bd.get("missing", 0),
            })
        export_safe_csv(export_csv, list(csv_rows[0].keys()), csv_rows, secrets)
        print(f"[✓] Exported before/after field comparison CSV to {export_csv}")
    if export_review_csv:
        q_rows = []
        for q_name, items in export_payload["review_queues"].items():
            for it in items:
                q_rows.append({
                    "queue": q_name,
                    "file_id": it["file_id"],
                    "name": it.get("name", ""),
                    "detail": "; ".join(
                        it.get("reasons")
                        or it.get("conflict_reasons")
                        or it.get("fields")
                        or it.get("low_fields")
                        or []
                    ),
                })
        headers_q = ["queue", "file_id", "name", "detail"]
        export_safe_csv(export_review_csv, headers_q, q_rows, secrets)
        print(f"[✓] Exported offline replay review queues CSV to {export_review_csv}")

    return export_payload


def run_analyze_acoustic(
    config: Config,
    db: Database,
    *,
    scope: str = "source",
    folder_id: str = "",
    file_ids: Optional[List[str]] = None,
    limit: int = 10,
    max_mib: float = 64.0,
    max_file_mib: float = 10.0,
    force: bool = False,
    reanalyze_outdated: bool = False,
    hydrate_headers: bool = True,
    header_cap_kib: int = 128,
    dry_run: bool = False,
    plan_only: bool = False,
    verbose: bool = False,
    export_json: Optional[Path] = None,
    export_csv: Optional[Path] = None,
) -> Dict[str, Any]:
    """Run bounded, resumable first-party local acoustic BPM + Camelot key analysis or stage readiness plan."""
    from tempfile import TemporaryDirectory
    from ..core.process import snapshot_database
    from ..core.scan_orchestrator import build_resumable_scan_plan, execute_acoustic_batch

    if plan_only:
        plan = build_resumable_scan_plan(db, config, scope=scope, folder_id=folder_id, file_ids=file_ids)
        print(f"\n=== RESUMABLE SCAN & ENRICHMENT STAGE PLAN (0 Network Requests, analyzer={plan.get('analyzer_version','')}) ===")
        print(f"  Scope: {plan['scope']} | Folder ID: {plan['folder_id'] or '(all)'} | Selected tracks: {plan['total_selected']}")
        for st in plan["stages"]:
            extra = ""
            if "bpm_promoted" in st:
                extra = (
                    f" (bpm_promoted={st['bpm_promoted']}, key_promoted={st['key_promoted']}, "
                    f"outdated_version={st.get('outdated_version', 0)})"
                )
            print(f"    - {st['stage']:12s}: completed={st['completed']:4d} | pending={st['pending']:4d}{extra}")
        print()
        if export_json:
            export_safe_json(export_json, plan, config.known_secrets())
        return plan

    creds = GoogleAuthManager(config).get_credentials(
        allow_interactive=not dry_run, persist_refresh=not dry_run
    )
    if not creds:
        print("[✗] Google authentication is required to stream bounded audio ranges from Google Drive.")
        return {"mode": "error", "error": "missing_google_credentials"}
    drive = DriveService(creds)

    def _exec(work_db: Database) -> Dict[str, Any]:
        return execute_acoustic_batch(
            config,
            work_db,
            drive,
            scope=scope,
            folder_id=folder_id,
            file_ids=file_ids,
            limit=limit,
            max_mib=max_mib,
            max_file_mib=max_file_mib,
            force=force,
            reanalyze_outdated=reanalyze_outdated,
            hydrate_headers=hydrate_headers,
            header_cap_kib=header_cap_kib,
        )

    if dry_run:
        with TemporaryDirectory(prefix="musicvault-acoustic-dry-") as td:
            snap_p = Path(td) / "acoustic_dry.sqlite"
            snapshot_database(db.db_path, snap_p)
            summary = _exec(Database(snap_p))
            summary["mode"] = "dry_run_disposable_db"
    else:
        summary = _exec(db)
        summary["mode"] = "applied_checkpointed"

    b_c = summary["bpm_confidence_counts"]
    k_c = summary["key_confidence_counts"]
    mib_used = summary["bytes_transferred"] / (1024.0 * 1024.0)
    hyd_kib = summary.get("hydration_bytes", 0) / 1024.0
    print(f"\n=== FIRST-PARTY LOCAL ACOUSTIC ANALYSIS ({summary['mode'].upper()} | v={summary.get('analyzer_version','')}) ===")
    print(f"  Tracks attempted:     {summary['attempted']} / {summary['selected_count']} (promoted={summary['candidates_promoted']})")
    print(
        f"  Header hydration:     hydrated={summary.get('hydrated_tracks', 0)} | cached_reused={summary.get('cached_hydration_reused', 0)} | "
        f"header_data={hyd_kib:.1f} KiB"
    )
    print(
        f"  BPM confidence:       HIGH={b_c['HIGH']} | MEDIUM={b_c['MEDIUM']} | LOW={b_c['LOW']} "
        f"(octave_corrected={summary['octave_corrected_count']}, disagreements={summary.get('bpm_disagreements', 0)})"
    )
    print(
        f"  Key confidence:       HIGH={k_c['HIGH']} | MEDIUM={k_c['MEDIUM']} | LOW={k_c['LOW']} "
        f"(disagreements={summary.get('key_disagreements', 0)})"
    )
    print(
        f"  Bandwidth & timing:   {mib_used:.2f} MiB / {max_mib:.1f} MiB cap | range_reqs={summary.get('range_requests', 0)} | "
        f"{summary['elapsed_seconds']:.2f}s ({summary['avg_ms_per_track']:.0f} ms/track) | 0 external provider calls\n"
    )

    if not verbose:
        summary = {
            **summary,
            "results": [
                {**r, "file_id": short_file_id(r["file_id"], verbose=False)}
                for r in summary.get("results", [])
            ],
        }
    secrets = config.known_secrets()
    if export_json:
        export_safe_json(export_json, summary, secrets)
        print(f"[✓] Exported acoustic analysis JSON to {export_json}")
    if export_csv and summary.get("results"):
        cols = [
            "file_id", "name", "status", "analyzer_version", "raw_bpm", "bpm_display", "bpm_confidence",
            "octave_corrected", "bpm_disagreement", "raw_key", "key", "key_confidence", "key_disagreement",
            "embedded_bpm_ref", "embedded_key_ref", "seconds_analyzed", "range_requests", "hydration_bytes",
            "bytes_transferred", "analysis_ms", "decode_method",
        ]
        export_safe_csv(export_csv, cols, summary["results"], secrets)
        print(f"[✓] Exported acoustic analysis CSV to {export_csv}")
    return summary


def run_sonovault_cleanup(
    config: Config,
    db: Database,
    *,
    apply: bool = False,
    create_backup: bool = False,
    backup_file: Optional[Path] = None,
    purge_all_free_tier: bool = False,
    sheet_snapshot: Optional[Path] = None,
    export_json: Optional[Path] = None,
) -> Dict[str, Any]:
    """Audit SonoVault Section 7 cache TTL & derived provenance, optionally purging expired records."""
    from ..core.licensing import audit_and_cleanup_sonovault

    try:
        report = audit_and_cleanup_sonovault(
            db,
            config,
            apply=apply,
            create_backup=create_backup,
            verified_backup_path=backup_file,
            purge_all_free_tier=purge_all_free_tier,
            sheet_snapshot=sheet_snapshot,
        )
    except DatabaseMigrationError as exc:
        err_clean = config.redact(exc)
        print(f"\n[✗] SonoVault compliance cleanup aborted safely: {err_clean}\n")
        return {"mode": "error", "error": err_clean}

    ca = report["candidates_audit"]
    da = report["derived_metadata_audit"]
    ac = report["cleanup_actions"]
    print(f"\n=== SONOVAULT SECTION 7 CACHE TTL & PROVENANCE AUDIT ({report['mode'].upper()}) ===")
    print(f"  Plan tier / TTL:      {report['plan_tier']} ({report['ttl_days']}d rolling TTL; cutoff={report['cutoff_utc'][:10]})")
    print(
        f"  Stored candidates:    total={ca['total_sonovault_candidates']} | within_ttl={ca['within_ttl_count']} | "
        f"expiring_7d={ca['expiring_within_7_days_count']} | expired={ca['expired_past_ttl_count']}"
    )
    if ca["earliest_rolling_expiry_utc"]:
        print(f"  Earliest TTL expiry:  {ca['earliest_rolling_expiry_utc']}")
    print(
        f"  Derived audit:        field_decisions={da['field_decisions_sonovault_rows']} | "
        f"sheet_locks={da['tracks_sheet_sonovault_locked_rows']} | compliant={da['compliant_zero_permanent_free_tier_exports']}"
    )
    print(
        f"  Cleanup actions:      eligible_to_purge={ac['eligible_candidates_to_purge']} | "
        f"purged_candidates={ac['purged_candidates']} | purged_cache={ac['purged_provider_cache']}\n"
    )
    if export_json:
        export_safe_json(export_json, report, config.known_secrets())
        print(f"[✓] Exported SonoVault compliance audit JSON to {export_json}")
    return report



def run_acoustic_audit(
    config: Config,
    db: Database,
    sample_limit: int = 100,
    export_json: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Read-only audit of stored first-party acoustic evidence.

    Reports which analyses came from an older analyzer and which stored acoustic candidates are
    therefore excluded from live Tracks write previews. Performs no network access and no writes.
    """
    from ..core.acoustic_audit import audit_acoustic_evidence

    db._ensure_additive_v3_extensions()
    with db._get_connection() as conn:
        payload = audit_acoustic_evidence(conn, sample_limit=sample_limit)

    analyses = payload["analyses"]
    candidates = payload["candidates"]
    reanalysis = payload["reanalysis"]
    print(f"\n=== ACOUSTIC EVIDENCE AUDIT (analyzer {payload['analyzer_version']}) ===")
    print(f"  Stored analyses:            {analyses['total']} (current: {analyses['current_analyzer_version']}, stale: {analyses['stale_analyzer_version']})")
    print(f"  Key confidence:             {analyses['by_key_confidence']}")
    print(f"  BPM confidence:             {analyses['by_bpm_confidence']}")
    print(f"  Acoustic candidates:        {candidates['total']} (current: {candidates['current_analyzer_version']}, stale: {candidates['stale_or_missing_version']})")
    print(f"  Blocked from live writes:   {candidates['stale_or_missing_version']} stale candidate(s)")
    print(f"  Targeted reanalysis:        {reanalysis['files_requiring_targeted_reanalysis']} file(s) (~{reanalysis['batches_of_25']} batch(es) of 25)")
    print("  [i] Stored chroma is not persisted, so rows cannot be re-scored offline; only re-analysis can re-derive mode/fold decisions.")
    if export_json:
        export_safe_json(export_json, payload, config.known_secrets())
        print(f"[✓] Exported acoustic audit to {export_json}")
    return payload


def _resolve_drive_service(config: Config, override: Optional[Any] = None) -> Optional[Any]:
    if override is not None:
        return override
    creds = GoogleAuthManager(config).get_credentials()
    if not creds:
        return None
    return DriveService(creds)


def run_move_plan(
    config: Config,
    db: Database,
    *,
    export_json: Optional[Path] = None,
    max_items: int = 10,
    allowlist_folder_ids: Optional[List[str]] = None,
    verbose: bool = False,
    drive_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Build a read-only, digest-bound Drive move plan from current evidence.

    Nothing is moved here: the plan carries move_authorized=False / executable=False and must be
    saved, reviewed and then executed by an explicit `move-execute --plan ... --confirm-sha256 ...`.
    """
    from ..core.drive_moves import build_move_plan

    drive = _resolve_drive_service(config, drive_override)
    if drive is None:
        print("[✗] Google authentication is required to build a Drive move plan.")
        return {"mode": "error", "error": "authentication_required"}

    plan = build_move_plan(
        db,
        config,
        drive,
        source_folder_id=config.source_folder_id,
        vault_folder_id=config.vault_folder_id,
        max_items=max_items,
        allowlist_folder_ids=allowlist_folder_ids or None,
    )
    counts = plan.get("counts", {})
    print("\n=== DRIVE MOVE PLAN (read-only) ===")
    print(f"  Plan SHA-256:               {plan['plan_sha256']}")
    print(f"  Scoped audio items:         {counts.get('scoped_audio_items', 0)}")
    print(f"  Executable moves:           {counts.get('executable_items', 0)} (max {plan.get('max_items')})")
    print(f"  Already correct (no-op):    {counts.get('already_correct', 0)}")
    print(f"  Held for review:            {counts.get('holds', 0)} {counts.get('holds_by_reason', {})}")
    print("  [!] move_authorized=False, executable=False. Review, then execute with the exact digest.")
    if export_json:
        export_safe_json(export_json, plan, config.known_secrets())
        print(f"[✓] Saved move plan to {export_json}")
    else:
        print("  [!] No --export-json given: this plan was not saved and cannot be executed yet.")
    return plan


def run_move_execute(
    config: Config,
    db: Database,
    *,
    plan_path: Optional[Path],
    confirm_sha256: str,
    max_items: int = 10,
    journal_path: Optional[Path] = None,
    drive_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """Execute exactly one approved Drive move plan. Requires the exact plan digest."""
    import json as _json

    from ..core.drive_moves import execute_move_plan

    if plan_path is None or not plan_path.is_file():
        raise RuntimeError("--execute requires an existing --plan JSON file.")
    if not confirm_sha256.strip():
        raise RuntimeError("--execute requires --confirm-sha256 matching the plan digest.")
    plan = _json.loads(plan_path.read_text(encoding="utf-8"))
    drive = _resolve_drive_service(config, drive_override)
    if drive is None:
        print("[✗] Google authentication is required to execute Drive moves.")
        return {"mode": "error", "error": "authentication_required"}

    result = execute_move_plan(
        config,
        db,
        drive,
        plan,
        confirm_sha256.strip(),
        max_items=max_items,
        journal_path=journal_path,
    )
    counts = result.get("counts", {})
    print("\n=== DRIVE MOVE EXECUTION ===")
    print(f"  Journal manifest:           {result.get('manifest_id')}")
    print(f"  Status:                     {result.get('status')}")
    print(f"  Moved / already correct:    {counts.get('moved', 0)} / {counts.get('already_correct', 0)}")
    print(f"  Conflicts / failed:         {counts.get('conflict', 0)} / {counts.get('failed', 0)}")
    print(f"  Unknown (reconcile):        {counts.get('unknown_needs_reconcile', 0)}")
    print(f"  Systemic aborts:            {counts.get('held_systemic_error', 0)}")
    return result


def run_move_rollback(
    config: Config,
    db: Database,
    *,
    manifest_id: str = "",
    plan_path: Optional[Path] = None,
    confirm_sha256: str = "",
    export_json: Optional[Path] = None,
    drive_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Rollback is a separately reviewed plan.

    Without `--plan`/`--confirm-sha256` this only builds the rollback plan from a move journal and
    prints its digest. Execution requires the saved plan and that exact digest.
    """
    import json as _json

    from ..core.drive_moves import build_rollback_plan, rollback_move_plan

    if plan_path is not None and confirm_sha256.strip():
        plan = _json.loads(plan_path.read_text(encoding="utf-8"))
        drive = _resolve_drive_service(config, drive_override)
        if drive is None:
            print("[✗] Google authentication is required to execute a rollback.")
            return {"mode": "error", "error": "authentication_required"}
        result = rollback_move_plan(config, db, drive, plan, confirm_sha256.strip())
        print("\n=== DRIVE MOVE ROLLBACK ===")
        print(f"  Status:                     {result.get('status')}")
        print(f"  Restored / skipped:         {result.get('counts', {})}")
        return result

    if not manifest_id.strip():
        raise RuntimeError("Pass --manifest <journal id> to build a rollback plan, or --plan + --confirm-sha256 to execute one.")
    plan = build_rollback_plan(db, manifest_id.strip())
    print("\n=== DRIVE MOVE ROLLBACK PLAN (read-only) ===")
    print(f"  Rollback SHA-256:           {plan['plan_sha256']}")
    print(f"  Files to restore:           {len(plan.get('items') or [])}")
    print(f"  Skipped (state changed):    {len(plan.get('skipped') or [])}")
    if export_json:
        export_safe_json(export_json, plan, config.known_secrets())
        print(f"[✓] Saved rollback plan to {export_json}")
    else:
        print("  [!] No --export-json given: rollback plan not saved.")
    return plan


def run_preflight(
    config: Config,
    db: Database,
    *,
    pilot_dir: Optional[Path] = None,
    sample_limit: int = 50,
    remote: bool = False,
    export_json: Optional[Path] = None,
    drive_override: Optional[Any] = None,
    sheets_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Read-only production pilot preflight.

    Verifies the local workspace, database integrity, remote target ids, pilot artifacts and current
    evidence counts. Performs no Sheets/Drive mutation and no database write. Remote checks are opt-in
    (`--remote`) and read-only.
    """
    from ..core.preflight import build_pilot_preflight

    drive = drive_override
    sheets = sheets_override
    if remote and (drive is None or sheets is None):
        creds = GoogleAuthManager(config).get_credentials()
        if not creds:
            raise RuntimeError("Google authentication is required for --remote preflight checks.")
        drive = drive or DriveService(creds)
        sheets = sheets or SheetsService(creds)

    payload = build_pilot_preflight(
        config,
        db,
        drive=drive,
        sheets=sheets,
        pilot_dir=pilot_dir,
        sample_limit=sample_limit,
    )
    env = payload["environment"]
    verdict = payload["verdict"]
    remote_targets = payload["remote_targets"]
    print("\n=== PRODUCTION PILOT PREFLIGHT (read-only) ===")
    print(
        f"  Config dir / DB:            {env['config_dir']} | {env['db_path']} "
        f"({'present' if env['db_exists'] else 'MISSING'})"
    )
    print(
        f"  DB integrity / storage:     {env['database_integrity'].get('status')} | "
        f"{env['storage_free_mib']} MiB free | lock_file={env['database_lock_file_present']}"
    )
    print(
        f"  Remote targets:             SHEET_ID={remote_targets.get('spreadsheet_id')} | "
        f"SOURCE={remote_targets.get('source_folder', {}).get('id')} | "
        f"VAULT={remote_targets.get('vault_folder', {}).get('id')}"
    )
    inv = payload["inventory"]
    if inv.get("status") == "checked":
        print(
            f"  Inventory:                  live_source={inv.get('live_source_tracks', 0)} "
            f"destination={inv.get('destination_tracks', 0)} "
            f"unique_membership={inv.get('unique_library_tracks', 0)} "
            f"distinct_ids={inv.get('unique_file_ids', {}).get('total_distinct', 'not_measured')} "
            f"quarantined={inv.get('quarantined_records', 0)}"
        )
        print(
            f"  Hydration / research:       {inv.get('hydration_status_counts', {})} | "
            f"{inv.get('research_status_counts', {})}"
        )
        print(f"  Review conflicts:           {inv.get('unresolved_conflicts', 0)}")
    else:
        print(f"  Inventory:                  NOT CHECKED ({inv.get('detail', inv.get('status'))})")
    ac = payload["acoustic"]
    if ac.get("status") == "checked":
        print(
            f"  Acoustic:                   analyses={ac['analyses']['total']} "
            f"stale={ac['analyses']['stale_analyzer_version']} "
            f"stale_candidates={ac['candidates']['stale_or_missing_version']} "
            f"unresolved_fold={ac['analyses'].get('unresolved_fold_total', 0)}"
        )
    else:
        print("  Acoustic:                   NOT CHECKED")
    sp = payload["sheets_pilot"]
    if sp.get("status") == "checked":
        print(
            f"  Sheets pilot (read-only):   eligible={sp.get('eligible_row_updates')} "
            f"planned={sp.get('planned_row_updates')} deferred={sp.get('deferred_row_updates')} "
            f"held={sp.get('held', {})}"
        )
    else:
        print(f"  Sheets pilot:               {str(sp.get('status')).upper()} ({sp.get('reason', sp.get('detail', ''))})")
    dp = payload["drive_pilot"]
    if dp.get("status") == "checked":
        print(
            f"  Drive pilot (read-only):    executable={dp['counts'].get('executable_items')} "
            f"already_correct={dp['counts'].get('already_correct')} holds={dp['counts'].get('holds')} "
            f"{dp.get('holds_by_reason', {})}"
        )
    else:
        print(f"  Drive pilot:                {str(dp.get('status')).upper()} ({dp.get('reason', dp.get('detail', ''))})")
    dur = payload["durability"]
    backups = dur["backups"]
    markers = dur["markers_and_journals"]
    print(
        f"  Backups:                    status={backups.get('backup_status', 'unknown')} "
        f"latest_integrity={backups.get('latest_backup_integrity', 'not_checked')} "
        f"last_recorded={'yes' if backups['last_backup_exists'] else 'no'} "
        f"files_in_config_dir={backups['backup_files_in_config_dir']}"
    )
    if markers.get("status") == "checked":
        print(
            f"  Apply markers / journals:   {markers['sheets_apply_markers']['by_state']} | "
            f"drive_journals={markers['drive_move_journals']['total']}"
        )
    else:
        print("  Apply markers / journals:   NOT CHECKED")
    pilot_check = dur.get("pilot_workspace_check", {})
    if pilot_check.get("status") == "checked":
        print(
            f"  Pilot DB comparison:        pilot_markers={pilot_check['pilot_markers']} "
            f"missing_here={len(pilot_check['missing_in_current_workspace'])}"
        )
    print(f"  Read-only planning ready:   {'YES' if verdict['read_only_planning_ready'] else 'NO'}")
    print("  Live writes enabled:        NO (preflight never executes)")
    if verdict["blocking_issues"]:
        print(f"  Blocking:                   {verdict['blocking_issues']}")
    if verdict["warnings"]:
        print(f"  Warnings:                   {verdict['warnings']}")
    if verdict["not_checked"]:
        print(f"  Not checked:                {verdict['not_checked']}")
    print()
    if export_json:
        export_safe_json(export_json, payload, config.known_secrets())
        print(f"[\u2713] Exported preflight JSON to {export_json}")
    return payload


def run_pilot_reconcile(
    config: Config,
    db: Database,
    *,
    sheets_manifest_id: str = "",
    drive_journal_id: str = "",
    export_json: Optional[Path] = None,
    export_csv: Optional[Path] = None,
    expectations_path: Optional[Path] = None,
    sheets_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Read-only per-file reconciliation of a Sheets apply and a Drive move journal.

    Nothing is retried, moved or compensated: each file gets an explicit state and next action, and is
    only marked fully organised when both remote outcomes are verified.
    """
    from ..core.pilot_reconcile import reconcile_pilot

    if not sheets_manifest_id.strip() and not drive_journal_id.strip():
        raise RuntimeError("reconcile-pilot requires --sheets-manifest and/or --drive-journal.")

    expectations = None
    sheet_index = None
    if expectations_path is not None:
        if not expectations_path.is_file():
            raise RuntimeError(f"Expectations file not found: {expectations_path}")
        import json as _json
        from ..services.sheets import SheetsService, _col_letter, validate_and_index_tracks_sheet

        raw_exp = _json.loads(expectations_path.read_text(encoding="utf-8"))
        expectations = raw_exp.get("rows") if isinstance(raw_exp, dict) else None
        if not isinstance(expectations, dict) or not expectations:
            raise RuntimeError("Expectations file must contain a non-empty 'rows' object keyed by Drive ID.")
        ro_sh = sheets_override
        if ro_sh is None:
            creds = GoogleAuthManager(config).get_credentials()
            if not creds:
                raise RuntimeError("Google authentication is required to check Sheets expectations.")
            ro_sh = SheetsService(creds)
        header_row = ro_sh.fetch_header_row(config.sheet_id, "Tracks!1:1")
        last_col = _col_letter(max(27, len(header_row)))
        raw_rows = ro_sh.fetch_master_rows(config.sheet_id, f"Tracks!A2:{last_col}")
        sheet_index = validate_and_index_tracks_sheet(header_row, raw_rows)

    payload = reconcile_pilot(
        db,
        sheets_manifest_id=sheets_manifest_id.strip(),
        drive_journal_id=drive_journal_id.strip(),
        expectations=expectations,
        sheet_index=sheet_index,
    )
    totals = payload["totals"]
    print("\n=== PILOT RECONCILIATION (read-only) ===")
    print(f"  Sheets artifact:            {payload['sheets'].get('status')} {payload['sheets'].get('manifest_id', '')}")
    print(f"  Drive journal:              {payload['drive'].get('status')} {payload['drive'].get('journal_id', '')}")
    print(f"  Files / organised:          {totals['files']} / {totals['organised']} (not organised: {totals['not_organised']})")
    print(f"  Sheets states:              {totals['sheets_states']}")
    print(f"  Drive states:               {totals['drive_states']}")
    print(f"  Next actions:               {totals['next_actions']}\n")

    secrets = config.known_secrets()
    if export_json:
        export_safe_json(export_json, payload, secrets)
        print(f"[\u2713] Exported reconciliation JSON to {export_json}")
    if export_csv:
        fields = [
            "file_id", "name", "sheets_state", "drive_state", "organised",
            "next_action", "sheets_row_num", "drive_detail",
        ]
        export_safe_csv(export_csv, fields, payload["rows"], secrets)
        print(f"[\u2713] Exported reconciliation CSV to {export_csv}")
    return payload


def run_reconcile_id_sets(
    config: Config,
    db: Database,
    *,
    export_json: Optional[Path] = None,
    sample_limit: int = 50,
    sheets_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """Read-only ID-set reconciliation between local membership and indexed Tracks rows."""
    from ..core.pilot_reconcile import reconcile_id_sets
    from ..services.sheets import SheetsService, _col_letter, validate_and_index_tracks_sheet

    ro_sh = sheets_override
    if ro_sh is None:
        creds = GoogleAuthManager(config).get_credentials()
        if not creds:
            raise RuntimeError("Google authentication is required for Tracks ID-set reconciliation.")
        ro_sh = SheetsService(creds)

    header_row = ro_sh.fetch_header_row(config.sheet_id, "Tracks!1:1")
    last_col = _col_letter(max(27, len(header_row)))
    raw_data_rows = ro_sh.fetch_master_rows(config.sheet_id, f"Tracks!A2:{last_col}")
    sheet_index = validate_and_index_tracks_sheet(header_row, raw_data_rows)
    payload = reconcile_id_sets(db, sheet_index, config, sample_limit=sample_limit)
    totals = payload["totals"]
    print("\n=== TRACKS ID-SET RECONCILIATION (read-only) ===")
    print(
        f"  Local inventory IDs:        {totals['local_inventory_ids']} "
        f"(source={totals['local_source_ids']}, destination={totals['local_destination_ids']}, "
        f"overlap={totals['local_overlap_ids']})"
    )
    print(
        f"  Indexed Tracks IDs:         {totals['sheet_indexed_unique_ids']} "
        f"(duplicate rows={totals['sheet_duplicate_rows']}, rows_without_id={totals['sheet_rows_without_id']})"
    )
    print(
        f"  Missing from Sheets:        {totals['missing_from_sheets']} "
        f"{payload['missing_from_sheets_by_scope']} (excluded/stale={totals['missing_from_sheets_excluded']})"
    )
    print(f"  Sheets-only IDs:            {totals['sheets_only']}")
    print(f"  Net (Sheets minus local):   {totals['net_sheet_minus_local']}\n")
    if export_json:
        export_safe_json(export_json, payload, config.known_secrets())
        print(f"[✓] Exported ID-set reconciliation JSON to {export_json}")
    return payload


def run_move_repair_membership(
    config: Config,
    db: Database,
    *,
    manifest_id: str,
    apply: bool = False,
    journal_path: Optional[Path] = None,
    drive_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """Read live parents and (optionally) converge local membership without repeating a move."""
    from ..core.drive_moves import repair_local_membership

    if not str(manifest_id or "").strip():
        raise RuntimeError("move-repair-membership requires --manifest <journal id>.")
    drive = drive_override
    if drive is None:
        creds = GoogleAuthManager(config).get_credentials()
        if not creds:
            raise RuntimeError("Google authentication is required for parent read-back.")
        drive = DriveService(creds)
    payload = repair_local_membership(
        config, db, drive, manifest_id.strip(), apply=apply, journal_path=journal_path
    )
    counts = payload["counts"]
    print("\n=== LOCAL MEMBERSHIP REPAIR (read-only) ===" if payload["read_only"] else "\n=== LOCAL MEMBERSHIP REPAIR (apply) ===")
    print(f"  Journal:                    {payload['journal_id']} ({payload['kind']})")
    print(f"  Counts:                     {counts}")
    if payload["read_only"]:
        print("  Mode:                       DRY-RUN (no local or remote mutation; pass --apply to converge)\n")
    else:
        print("  Mode:                       APPLIED (local membership only; no Drive move repeated)\n")
    return payload
