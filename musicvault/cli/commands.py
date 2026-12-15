"""
Command implementations for Music Vault Manager v2.0.4 (Read-only library processing).
Implements local status diagnostics, verified DB backups, transactional inventory scanning,
bandwidth-bounded audio hydration, resumable online research, selective dry-run-first recovery,
real read-only Sheets/Drive preview, and isolated offline benchmarks.
"""
import json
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
from ..core import live_progress
from ..core.hydrator import hydrate_live_inventory
from ..core.inventory import scan_root
from ..core.live_progress import progress_operation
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
    from ..core.process import detect_engine_jobs

    env_info = detect_environment()
    engine = detect_engine_jobs()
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
        "engine_jobs": engine,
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
    if engine.get("available"):
        print(
            f"  Engine jobs:    {engine.get('engine_job_count', 0)} active | "
            f"tmux sessions: {engine.get('tmux_session_count', 0)} (tmux is not an engine job)"
        )
    else:
        print(f"  Engine jobs:    Unknown ({engine.get('reason', 'process table unavailable')})")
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


@progress_operation("Library scan", operation_name="scan")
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


@progress_operation("Metadata hydration", operation_name="hydrate")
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
        live = live_progress.current()
        if live is not None:
            if live.total != total:
                live.set_total(total)
            low = str(status or "").lower()
            if "fail" in low or "error" in low:
                counters = {"failed": 1}
            elif "held" in low or "unresolved" in low or "title" in low or "ambiguous" in low:
                counters = {"held": 1}
            elif "skip" in low or "preserved" in low:
                counters = {"skipped": 1}
            else:
                counters = {"recovered": 1}
            live.item(tr.name or tr.file_id, counters=counters)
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


_RESEARCH_CSV_FIELDS = [
    "file_id",
    "name",
    "artist",
    "title",
    "research_status",
    "research_incomplete",
    "attempts",
    "deferrals",
    "next_retry_utc",
    "candidates_count",
    "genre",
    "subgenre",
    "key",
    "bpm",
    "genre_confidence",
    "subgenre_confidence",
    "key_confidence",
    "bpm_confidence",
    "genre_state",
    "subgenre_state",
    "key_state",
    "bpm_state",
    "genre_reason",
    "subgenre_reason",
    "key_reason",
    "bpm_reason",
    "core_fields_ready",
    "readiness_reasons",
    "resolution_status",
    "run_attempt_state",
    "run_defer_reason_code",
    "queue_state",
    "research_error",
]

_CORE_DISPLAY_FIELDS = ("genre", "subgenre", "key", "bpm")

# Read-only queue classification for exports; mirrors db.get_research_queue_diagnostics without
# writing anything. This is a research state, never a move authorization.
def _research_queue_state(track: Track, now_iso: str) -> str:
    if track.quarantined:
        return "excluded_quarantined"
    if track.content_stale:
        return "excluded_stale"
    if not (track.metadata.artist.strip() and track.metadata.title.strip()):
        return "excluded_missing_identity"
    if track.research_version and track.metadata.version and track.research_version != track.metadata.version:
        return "eligible_due_version_changed"
    status = track.research_status or "pending"
    next_retry = (track.research_next_retry_utc or "").strip()
    if status == "unresolved":
        return "unresolved_blocked"
    if status == "pending":
        return "deferred_retry" if (next_retry and next_retry > now_iso) else "eligible_due"
    if status == "retryable_failure" or track.research_incomplete:
        if track.research_attempts >= 3:
            return "exhausted_retry_limit"
        return "deferred_retry" if (next_retry and next_retry > now_iso) else "eligible_due"
    if status in ("success", "partial", "no_match"):
        return "researched_complete"
    return f"other_status:{status}"


def _resolution_status(candidates: List[Any]) -> str:
    if not candidates:
        return "no_candidates"
    rejected = {"Identity mismatch", "Version conflict", "ISRC conflict", "Duration conflict"}
    if any((c.verification or "") in ("ISRC supported", "Duration supported") for c in candidates):
        return "recording_verified"
    if any((c.verification or "") not in rejected for c in candidates):
        return "review_only"
    return "rejected_only"


def _core_fields_readiness(fields: Dict[str, Any]) -> tuple[bool, str]:
    """Read-only readiness view of the four core metadata fields (never a write authorization).

    Delegates to the shared validation rule so research exports, status and the full-library
    validation pipeline cannot drift into different acceptance definitions.
    """
    from ..core.validation import core_fields_readiness

    return core_fields_readiness(fields)


def _research_report_rows(
    db: Database,
    verbose: bool,
    run_events: Optional[Dict[str, Dict[str, str]]] = None,
    artist_rules: Optional[List[Any]] = None,
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Build the additive per-track research export (CSV rows + JSON records) in two bulk reads.

    Uses the existing resolver on already-stored candidates only: no provider requests, no writes,
    and unresolved values stay empty/None rather than being filled with a guess.
    """
    from datetime import datetime, timezone

    from ..core.progress import resolve_display_fields

    run_events = run_events or {}
    now_iso = datetime.now(timezone.utc).isoformat()
    tracks = db.get_all_tracks(live_only=True)
    cands_map = db.get_candidates_map([t.file_id for t in tracks])
    csv_rows: List[Dict[str, Any]] = []
    json_rows: List[Dict[str, Any]] = []
    for t in tracks:
        cands = cands_map.get(t.file_id, [])
        fields = resolve_display_fields(t.metadata, cands, artist_rules=artist_rules, file_id=t.file_id)
        ready, readiness_reason = _core_fields_readiness(fields)
        ev = run_events.get(t.file_id) or {}
        csv_row: Dict[str, Any] = {
            "file_id": short_file_id(t.file_id, verbose=verbose),
            "name": t.name,
            "artist": t.metadata.artist,
            "title": t.metadata.title,
            "research_status": t.research_status,
            "research_incomplete": t.research_incomplete,
            "attempts": t.research_attempts,
            "deferrals": t.research_deferrals,
            "next_retry_utc": t.research_next_retry_utc,
            "candidates_count": len(cands),
            "core_fields_ready": ready,
            "readiness_reasons": readiness_reason,
            "resolution_status": _resolution_status(cands),
            "run_attempt_state": ev.get("attempt_state", "not_in_this_run"),
            "run_defer_reason_code": ev.get("defer_reason_code", ""),
            "queue_state": _research_queue_state(t, now_iso),
            "research_error": t.research_error or "",
        }
        for name in _CORE_DISPLAY_FIELDS:
            item = fields[name]
            csv_row[name] = item.value
            csv_row[f"{name}_confidence"] = item.confidence
            csv_row[f"{name}_state"] = item.state
            csv_row[f"{name}_reason"] = item.reason
        csv_rows.append(csv_row)

        json_rows.append(
            {
                "file_id": t.file_id,
                "name": t.name,
                "artist": t.metadata.artist,
                "title": t.metadata.title,
                "research_status": t.research_status,
                "research_incomplete": bool(t.research_incomplete),
                "research_attempts": t.research_attempts,
                "research_deferrals": t.research_deferrals,
                "research_next_retry_utc": t.research_next_retry_utc or None,
                "research_error": t.research_error or None,
                "candidates_count": len(cands),
                "resolution_status": _resolution_status(cands),
                "queue_state": _research_queue_state(t, now_iso),
                "run_attempt_state": ev.get("attempt_state", "not_in_this_run"),
                "run_defer_reason_code": ev.get("defer_reason_code") or None,
                "core_fields_ready": ready,
                "readiness_reasons": readiness_reason,
                "fields": {
                    name: {
                        # null (never "Unknown") for unresolved structured data
                        "value": fields[name].value or None,
                        "confidence": fields[name].confidence or None,
                        "state": fields[name].state,
                        "provenance": fields[name].reason or None,
                        "hint": fields[name].hint or None,
                    }
                    for name in _CORE_DISPLAY_FIELDS
                },
            }
        )
    return csv_rows, json_rows


@progress_operation("Metadata research", operation_name="research")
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
    quiet: bool = False,
) -> Any:
    """
    Run resumable online metadata research for eligible live tracks with known identity.
    Never prints fake completion when 0 tracks were attempted.
    """
    from ..core.progress import ResearchProgressReporter, should_use_color

    started = time.monotonic()
    color = should_use_color()
    run_events: Dict[str, Dict[str, str]] = {}
    reporter_holder: Dict[str, Any] = {}

    def _reporter(total: int) -> Any:
        if "r" not in reporter_holder:
            reporter_holder["r"] = ResearchProgressReporter(
                total=total,
                write=print,
                color=color,
                verbose=verbose,
                started_at=started,
            )
        return reporter_holder["r"]

    def _on_progress_event(ev: Any, track: Track) -> None:
        live = live_progress.current()
        if live is not None:
            if live.total != ev.total:
                live.set_total(ev.total)
            if ev.kind == "deferred":
                counters = {"skipped": 1, "deferred": 1}
            elif ev.status in ("success", "partial"):
                counters = {"recovered": 1}
            elif ev.status == "no_match":
                counters = {"skipped": 1}
            elif ev.status == "unresolved":
                counters = {"held": 1}
            elif ev.status in ("retryable_failure", "permanent_unsupported"):
                counters = {"failed": 1}
            else:
                counters = {}
            live.item(
                track.name or ev.file_id,
                counters=counters or None,
            )
        if ev.kind == "deferred":
            run_events[ev.file_id] = {
                "attempt_state": "deferred_without_attempt",
                "defer_reason_code": ev.reason_code or "unknown",
            }
        else:
            run_events[ev.file_id] = {"attempt_state": "attempted", "defer_reason_code": ""}
        if quiet:
            return
        rep = _reporter(ev.total)
        if ev.kind == "deferred":
            rep.deferred(ev, track.metadata)
        else:
            rep.attempt(ev, track.metadata)

    with termux_wake_lock():
        summary = execute_research_batch(
            config=config,
            db=db,
            limit=limit,
            force_refresh=force_refresh,
            include_title_only=include_title_only,
            enable_wikidata_fallback=enable_wikidata,
            providers_override=providers_override,
            progress_event_callback=_on_progress_event,
        )

    if not quiet and "r" in reporter_holder:
        for line in reporter_holder["r"].finish():
            print(line)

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
        artist_rules = None
        try:
            artist_rules = load_artist_rules(db=db, config=config, active_only=True)
        except Exception as exc:  # read-only export must not fail the run
            print(f"  [i] Artist rules unavailable for export ({type(exc).__name__}); using default rules.")
        csv_rows, json_rows = _research_report_rows(
            db, verbose=verbose, run_events=run_events, artist_rules=artist_rules
        )
        scope = db.research_scope_report(include_title_only=include_title_only)
        payload = dict(summary.__dict__)
        payload["schema"] = "v2.0.8_research"
        payload["counting_semantics"] = {
            "attempted": "queue positions whose lookup completed this run (with or without an HTTP call)",
            "attempts_consumed": "positions that incremented tracks.research_attempts",
            "attempted_with_deferral": (
                "positions that were attempted but recorded a deferral instead of consuming an attempt; "
                "attempted = attempts_consumed + attempted_with_deferral"
            ),
            "deferred_without_attempt": "positions skipped for provider cooldown/budget without a lookup",
            "providers": "provider_telemetry counts HTTP calls; provider_outcome_counts counts per-track provider answers",
        }
        payload["scope_reconciliation"] = scope
        payload["tracks"] = json_rows
        if export_json:
            export_safe_json(export_json, payload, secrets)
            print(f"[✓] Exported research JSON summary to {export_json}")
        if export_csv:
            if csv_rows:
                export_safe_csv(export_csv, _RESEARCH_CSV_FIELDS, csv_rows, secrets)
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
        f"  Queue reconciliation:  eligible={summary.queue_size} = attempted {summary.attempted} "
        f"({summary.attempts_consumed} attempts consumed + {summary.attempted_with_deferral} attempted-with-deferral) "
        f"+ deferred_without_attempt {summary.deferred_without_attempt} + unattempted {summary.unattempted_in_queue}"
    )
    if summary.unattempted_in_queue:
        print(f"  [!] Unattempted:       {summary.unattempted_in_queue} ({summary.unattempted_reason})")
    if summary.deferred_reason_counts:
        reasons = ", ".join(f"{k}={v}" for k, v in sorted(summary.deferred_reason_counts.items()))
        print(f"  Deferral reasons:      {reasons}")
    if summary.run_exit_reason:
        print(f"  Run exit reason:       {summary.run_exit_reason}")
    print(
        f"  Traffic diagnostics:   actual_http_requests={summary.total_actual_http_requests} | "
        f"cache_hits={summary.total_cache_hits} (provider-level; track outcomes are counted separately)"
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
                    f"ok={stats.get('ok', 0)}, empty={stats.get('empty', 0)}, "
                    f"rate_lim={stats.get('rate_limited', 0)}, "
                    f"auth_err={stats.get('auth_errors', 0)}, quota_err={stats.get('quota_exceeded', 0)}, "
                    f"req_err={stats.get('request_errors', 0)}, "
                    f"err={stats.get('server_errors', 0) + stats.get('network_errors', 0) + stats.get('timeouts', 0)}, "
                    f"local_lookups={stats.get('local_lookups', 0)}"
                )
    if summary.provider_outcome_counts:
        print("  Provider per-track outcomes:")
        for p_name, counts in sorted(summary.provider_outcome_counts.items()):
            breakdown = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
            print(f"    - {p_name}: {breakdown}")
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
    if not quiet and "r" in reporter_holder and reporter_holder["r"].eta_printed:
        print("  [i] The ETA shown above covers the current pass only; it is not a library-completion estimate.")
    for issue in summary.actionable_issues:
        print(f"  [!] Provider issue: {config.redact(issue)}")
    if summary.interrupted:
        print("  [!] Interrupted by user (Ctrl+C). Completed per-track checkpoints saved.")
    print()

    _write_research_exports()

    return summary


_DEFER_REASON_TEXT_MAP = (
    ("cooling down", "provider_cooldown"),
    ("budget", "provider_request_budget"),
    ("no applicable provider request", "no_applicable_provider"),
    ("blocked", "provider_blocked"),
)


def defer_reason_code_from_text(text: str) -> str:
    """Map a persisted deferral reason sentence to a stable machine-readable code."""
    low = (text or "").lower()
    for needle, code in _DEFER_REASON_TEXT_MAP:
        if needle in low:
            return code
    return "unknown" if (text or "").strip() else ""


def _provider_configuration_state(config: Config) -> Dict[str, Any]:
    """Describe every catalogue provider without contacting it (no network calls)."""
    from ..core.provider_policy import (
        CAPABILITIES,
        DEFAULT_ORDER,
        ProviderPolicy,
        effective_provider_policy,
    )

    policy = None
    policy_error = ""
    try:
        policy = ProviderPolicy(config)
    except Exception as exc:  # invalid optional policy config must be reported, not raised
        policy_error = config.redact(f"{type(exc).__name__}: {exc}")

    families = list(DEFAULT_ORDER) + ["wikidata"]
    configured = {
        "musicbrainz": True,
        "discogs": bool(config.discogs_token),
        "hdrr": config.get_bool("HDRR_ENABLED", True),
        "audiometa": bool(config.audiometa_api_key),
        "sonovault": bool(config.sonovault_api_key),
        "wikidata": True,
    }
    state: Dict[str, Any] = {}
    for fam in families:
        entry: Dict[str, Any] = {
            "configured": bool(configured.get(fam, False)),
            "capabilities": sorted(CAPABILITIES.get(fam, set())),
            "disabled_by_policy": bool(policy is not None and fam in policy.disabled),
            "fallback_only": bool(policy is not None and fam in policy.fallback),
            "required": (
                bool(policy is not None and policy.required is not None and fam in policy.required)
            ),
            "in_priority_order": bool(
                policy is not None
                and any(fam in fams for fams in policy.order.values())
            ),
        }
        if fam == "hdrr":
            entry["offline_only"] = config.get_bool("HDRR_OFFLINE_ONLY", False)
        if fam == "sonovault":
            entry["mode"] = (config.get("SONOVAULT_MODE", "fallback") or "fallback").strip()
        if fam in ("sonovault", "hdrr", "musicbrainz"):
            # Configured state alone is not permission: report the effective call scope explicitly.
            entry["effective"] = effective_provider_policy(config, fam)
        state[fam] = entry
    return {
        "providers": state,
        "policy_error": policy_error,
        "provider_priority_json": (config.get("PROVIDER_PRIORITY_JSON", "") or "").strip(),
        "disabled_research_providers": (config.get("DISABLED_RESEARCH_PROVIDERS", "") or "").strip(),
        "fallback_research_providers": (config.get("FALLBACK_RESEARCH_PROVIDERS", "") or "").strip(),
        "required_research_providers": (config.get("REQUIRED_RESEARCH_PROVIDERS", "") or "").strip(),
        "musicbrainz_delay_seconds": config.get("MUSICBRAINZ_REQUEST_DELAY_SECONDS", "1.5") or "1.5",
        "hdrr_delay_seconds": config.get("HDRR_REQUEST_DELAY_SECONDS", "2.0") or "2.0",
        "provider_terms_cleared": config.provider_terms_cleared,
    }


def run_research_status(
    config: Config,
    db: Database,
    verbose: bool = False,
    export_json: Optional[Path] = None,
    samples: int = 5,
    scope: str = "source",
) -> Dict[str, Any]:
    """
    Read-only research and provider diagnostics (zero network calls, zero writes).

    Explains inventory scope, provider configuration/availability, cooldowns and retry deadlines,
    the last run's per-provider answers, and why outstanding research work remains.

    ``scope="library"`` additionally reports whole-library independent validation state for both
    authorized roots (the same read-only plan used by ``musicvault validate --dry-run``).
    """
    from ..core.provider_policy import AUDIT_NAMES

    requested_scope = scope
    scope = db.research_scope_report(sample_limit=max(0, int(samples)))
    queue = db.get_research_queue_diagnostics()
    # The same selectors the scheduler uses, resolved through the same scope contract, so this
    # report can never say "0 due" while the engine has thousands of overdue retry stamps.
    queue_all = db.get_research_queue_diagnostics(scope="all")
    work = db.get_research_work_breakdown(scope="all")
    last_run = db.get_last_research_run_summary()
    provider_state = {k: v for k, v in (db.get_all_provider_operational_states() or {}).items()}

    payload: Dict[str, Any] = {
        "schema": "v2.1.0_research_status",
        "requested_scope": requested_scope,
        "scope": scope,
        "queue": queue,
        "queue_all_roots": queue_all,
        "work": work,
        "last_run": last_run,
        "providers": _provider_configuration_state(config),
        "operational_state": provider_state,
    }
    validation_plan: Optional[Dict[str, Any]] = None
    if requested_scope == "library":
        from ..core.validation import plan_validation

        validation_plan = plan_validation(db, config, scope="library", sample_limit=max(0, int(samples)))
        payload["validation"] = validation_plan["summary"]
        payload["validation_records"] = validation_plan["records"]
        # Whole-library, source-only and Vault verdicts stay separate (overlap counted in both roots).
        verdicts_by_location = validation_plan["summary"].get("verdicts_by_location") or {}
        payload["validation_scopes"] = {
            "library": validation_plan["summary"]["verdicts"],
            "source": {
                verdict: verdicts_by_location.get("source_only", {}).get(verdict, 0)
                + verdicts_by_location.get("both", {}).get(verdict, 0)
                for verdict in validation_plan["summary"]["verdicts"]
            },
            "vault": {
                verdict: verdicts_by_location.get("destination_only", {}).get(verdict, 0)
                + verdicts_by_location.get("both", {}).get(verdict, 0)
                for verdict in validation_plan["summary"]["verdicts"]
            },
        }

    width = min(get_terminal_width(), 78)
    print("\n" + "=" * width)
    print(f"  RESEARCH STATUS — v{__version__} (read-only, 0 network calls)")
    print("=" * width)
    print(
        f"  Inventory:      records={scope['total_records']} | unique_file_ids={scope['unique_library_file_ids']} "
        f"(source={scope['source_membership_file_ids']}, destination={scope['destination_membership_file_ids']})"
    )
    print(
        f"  Research scope: live_source={scope['live_source_records']} | "
        f"with_identity={scope['live_source_with_identity']} | reconciled={scope['reconciles']}"
    )
    for name, count in sorted(scope["buckets"].items()):
        print(f"    - {name}: {count}")
    # Read-only review list for legitimate exclusions/ambiguity (never a re-queue action).
    review_buckets = (
        "live_source_unresolved_blocked",
        "live_source_exhausted_retry",
        "live_source_missing_identity",
        "live_source_title_only_excluded",
        "quarantined",
    )
    for name in review_buckets:
        ids = (scope.get("bucket_samples") or {}).get(name) or []
        if ids:
            shown = ", ".join(short_file_id(fid, verbose=verbose) for fid in ids)
            print(f"      review {name} ({len(ids)} shown): {shown}")
    print(
        f"  Queue(source):  due_now={queue['due_now']} | deferred_not_due={queue['deferred_retry_not_due']} | "
        f"exhausted_cap={queue['exhausted_retry_limit']} | unresolved_blocked={queue['unresolved_blocked']} | "
        f"completed_clean={queue['completed_clean']} | zero_attempt={queue.get('legacy_zero_attempt_due', 0)}"
    )
    print(
        f"  Queue(all):     due_now={queue_all['due_now']} | deferred_not_due={queue_all['deferred_retry_not_due']} | "
        f"exhausted_cap={queue_all['exhausted_retry_limit']} | unresolved_blocked={queue_all['unresolved_blocked']} | "
        f"completed_clean={queue_all['completed_clean']} | zero_attempt={queue_all.get('legacy_zero_attempt_due', 0)}"
    )
    totals = work["totals"]
    print(
        f"  Research work:  terminal={totals['terminal_complete']} | eligible={totals['research_eligible']} "
        f"({totals['completion_percent']}% complete) | remaining={totals['work_remaining']} | "
        f"legacy_zero_attempt={totals['legacy_zero_attempt']} | deferred_future={totals['deferred_future']}"
    )
    for root_name, root in work["roots"].items():
        print(
            f"    {root_name.capitalize():<12} terminal={root['terminal_complete']} "
            f"of {root['research_eligible']} eligible ({root['completion_percent']}%) "
            f"| due={root['pending_due']} | deferred={root['deferred_future']} | "
            f"zero_attempt={root['legacy_zero_attempt']}"
        )
    if queue_all.get("earliest_next_retry_utc"):
        print(f"  Next retry:     {queue_all['earliest_next_retry_utc']} (future timestamps only)")
    if last_run.get("stale_past_retry_count"):
        print(
            f"  Past retries:   {last_run['stale_past_retry_count']} elapsed deadline(s) in the last "
            "batch are history, not the next retry"
        )
    if queue.get("active_provider_cooldowns"):
        for fam, st in sorted(queue["active_provider_cooldowns"].items()):
            print(
                f"  Cooldown:       {fam} until {st.get('cooldown_until_utc') or 'unknown'} "
                f"({st.get('remaining_cooldown_seconds', 0)}s) reason={st.get('error_kind') or '-'}"
            )

    print("-" * width)
    print("  Providers (configured means credentials/flag present; 0 calls is not proof of failure):")
    providers = payload["providers"]["providers"]
    for fam, info in providers.items():
        label = AUDIT_NAMES.get(fam, fam.capitalize())
        flags = []
        if info.get("disabled_by_policy"):
            flags.append("DISABLED_BY_POLICY")
        if info.get("fallback_only"):
            flags.append("FALLBACK_ONLY")
        if info.get("required"):
            flags.append("REQUIRED")
        if info.get("offline_only"):
            flags.append("OFFLINE_ONLY")
        op = provider_state.get(fam) or {}
        availability = "AVAILABLE"
        if op.get("cooldown_active"):
            availability = f"COOLDOWN until {op.get('cooldown_until_utc')}"
        elif op.get("last_status") in ("auth_error", "quota_exceeded"):
            availability = str(op.get("last_status")).upper()
        if not info.get("configured"):
            availability = "NOT_CONFIGURED"
        print(
            f"    - {label:<12} configured={str(info.get('configured')).lower():<5} "
            f"state={availability} {' '.join(flags)}".rstrip()
        )
        if info.get("mode"):
            print(f"      mode={info['mode']} (fallback-only providers run when primaries are incomplete)")
        effective = info.get("effective") or {}
        if effective:
            print(
                f"      effective={effective.get('effective_state', 'unknown')} "
                f"fresh_calls={str(effective.get('allows_fresh_calls')).lower()} "
                f"scope={effective.get('fresh_call_scope', '-')} "
                f"cache_usable={str(effective.get('cache_evidence_usable')).lower()}"
            )
    if payload["providers"]["policy_error"]:
        print(f"  [!] Provider policy config invalid: {payload['providers']['policy_error']}")

    print("-" * width)
    if last_run.get("tracks"):
        print(
            f"  Last run:       watermark={last_run['watermark_utc']} tracks={last_run['tracks']}"
            f"{' (truncated)' if last_run.get('truncated') else ''}"
        )
        if last_run.get("track_status"):
            print(
                "    track_status: "
                + ", ".join(f"{k}={v}" for k, v in sorted(last_run["track_status"].items()))
            )
        for prov, counts in sorted((last_run.get("provider_outcomes") or {}).items()):
            print(f"    {prov}: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
        if last_run.get("errors"):
            for msg, count in sorted(last_run["errors"].items(), key=lambda kv: -kv[1])[:5]:
                print(f"    reason ({count}): {config.redact(msg)}")
    else:
        print("  Last run:       no recorded research batch in this database")

    reasons: List[str] = []
    if queue_all["due_now"]:
        reasons.append(
            f"{queue_all['due_now']} eligible track(s) are due now across both roots; "
            "run 'musicvault run' to continue (no forced refresh is needed)."
        )
    if queue_all.get("legacy_zero_attempt_due"):
        reasons.append(
            f"{queue_all['legacy_zero_attempt_due']} terminal-looking record(s) have no engine attempt "
            "(backfilled status); they are eligible for one real attempt and are not counted as complete."
        )
    if queue["deferred_retry_not_due"]:
        reasons.append(
            f"{queue['deferred_retry_not_due']} track(s) are deferred until {queue.get('earliest_next_retry_utc') or 'their retry window'}; "
            "these are provider-paced retries, not failures."
        )
    if queue["exhausted_retry_limit"]:
        reasons.append(
            f"{queue['exhausted_retry_limit']} track(s) reached the retry cap (3 attempts); review them read-only "
            "before any targeted re-queue."
        )
    if queue["unresolved_blocked"]:
        reasons.append(
            f"{queue['unresolved_blocked']} track(s) are blocked by provider auth/quota or a missing endpoint; "
            "inspect 'musicvault research-status' provider state (no blanket retry)."
        )
    if not reasons:
        reasons.append("No due, deferred or blocked research work is outstanding.")
    print("-" * width)
    print("  Why work remains / what to do:")
    for reason in reasons:
        print(f"    - {config.redact(reason)}")
    if validation_plan is not None:
        from ..core.validation import validation_summary_lines

        print("-" * width)
        print("  Whole-library independent validation (read-only plan; legacy/manual values are not verification):")
        for line in validation_summary_lines(validation_plan["summary"]):
            print(line)
        for scope_name, scope_verdicts in (payload.get("validation_scopes") or {}).items():
            print(
                f"  {scope_name.capitalize():<12} "
                + " | ".join(f"{k}={v}" for k, v in scope_verdicts.items())
            )
        for verdict in ("held_review", "review_partial", "pending"):
            ids = (validation_plan["summary"].get("samples") or {}).get(verdict) or []
            if ids:
                shown = ", ".join(short_file_id(fid, verbose=verbose) for fid in ids)
                print(f"      review {verdict} ({len(ids)} shown): {shown}")
    print(
        "  Scope note:     research eligibility is root-agnostic: 'run --scope all' treats source "
        "and Vault records the same way, and folder placement in the Vault is never evidence of "
        "metadata completeness. Completed engine evidence is preserved wherever the file lives."
    )
    if validation_plan is not None:
        print(
            "  Validation:     both roots are validated by the same engine policy; "
            "run 'musicvault validate --dry-run' to plan, then a bounded 'musicvault validate' pass."
        )
    print()

    if export_json:
        export_safe_json(export_json, payload, config.known_secrets())
        print(f"[✓] Exported research status JSON to {export_json}")
    return payload


def run_validate(
    config: Config,
    db: Database,
    *,
    scope: str = "library",
    limit: int = 10,
    dry_run: bool = False,
    max_mib: float = 32.0,
    max_file_mib: float = 2.0,
    resume: bool = False,
    file_ids: Optional[List[str]] = None,
    verbose: bool = False,
    quiet: bool = False,
    export_json: Optional[Path] = None,
    export_csv: Optional[Path] = None,
    providers_override: Optional[Dict[str, Any]] = None,
    drive_override: Optional[Any] = None,
    stage_runners: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Full-library independent validation using the existing engine stages for every authorized root.

    Read-only when ``dry_run`` (no network, no writes). Otherwise bounded: only tracks whose
    evidence is missing or insufficient are queued, hydration -> research -> acoustic run in the
    existing implementations, and no Drive move, rename, deletion or Sheets write is ever performed.
    """
    from ..core import validation as validation_core
    from ..core.progress import render_metadata_line, should_use_color, short_track_name

    color = should_use_color()
    requested_ids = [str(fid).strip() for fid in (file_ids or []) if str(fid).strip()]
    if requested_ids:
        known_ids = {t.file_id for t in db.get_all_tracks(live_only=False)}
        unknown_ids = [fid for fid in requested_ids if fid not in known_ids]
        if not (set(requested_ids) & known_ids):
            print("[✗] No requested exact file ID exists in the stored inventory; nothing was selected.")
            return {
                "mode": "error",
                "error": "no_known_file_ids",
                "selection": {
                    "mode": "exact_file_ids",
                    "requested_file_ids": requested_ids,
                    "unknown_file_ids": unknown_ids,
                    "known_selected": 0,
                    "expanded_beyond_allowlist": False,
                },
            }
        if unknown_ids:
            print(f"[!] Ignoring {len(unknown_ids)} unknown exact file ID(s); the allowlist never expands.")

    drive = drive_override
    if not dry_run and drive is None and stage_runners is None:
        creds = GoogleAuthManager(config).get_credentials()
        if not creds:
            print("[✗] Google authentication is required to inspect Drive audio for validation stages.")
            return {"mode": "error", "error": "missing_google_credentials"}
        drive = DriveService(creds)

    with termux_wake_lock():
        result = validation_core.run_validation(
            config,
            db,
            scope=scope,
            limit=limit,
            dry_run=dry_run,
            max_mib=max_mib,
            max_file_mib=max_file_mib,
            resume=resume,
            file_ids=requested_ids or None,
            drive=drive,
            providers_override=providers_override,
            stage_runners=stage_runners,
        )

    summary = result.get("plan_after") or result["plan_before"]
    width = min(get_terminal_width(), 78)
    records = result.get("records") or []
    if not quiet:
        print("\n" + "=" * width)
        print(
            f"  FULL-LIBRARY VALIDATION — v{__version__} (scope={scope}, mode={result['mode']}, "
            f"validation={result['validation_version']})"
        )
        print("=" * width)
        for line in validation_core.validation_summary_lines(summary):
            print(line)
        selection = (result.get("plan_before") or {}).get("selection") or {}
        if selection.get("mode") == "exact_file_ids":
            print(
                f"  Allowlist:   requested={len(selection.get('requested_file_ids') or [])} "
                f"known={selection.get('known_selected', 0)} "
                f"unknown={len(selection.get('unknown_file_ids') or [])} (never expanded)"
            )
        print(f"  Batch:       selected={result['batch']['selected']} of "
              f"pending_total={result['batch']['pending_total']} (limit={limit})")
        if result.get("run_id"):
            print(f"  Run ledger:  validation_runs.run_id={result['run_id']} (continue with --resume)")
        aggregate = result.get("aggregate") or {}
        totals = aggregate.get("totals") or {}
        if totals:
            print(
                f"  Aggregate:   attempted={totals.get('attempted', 0)} "
                f"bytes={totals.get('bytes_transferred', 0)} "
                f"provider_calls={totals.get('provider_calls', 0)} "
                f"cache_hits={totals.get('provider_cache_hits', 0)} "
                f"deferrals={totals.get('deferrals', 0)}"
            )
        for stage in validation_core.STAGE_ORDER:
            stage_info = result["stages"].get(stage)
            if not stage_info:
                continue
            if stage_info.get("skipped") and stage_info.get("planned_count") is None:
                print(f"  Stage {stage:<9} skipped ({stage_info['skipped']})")
            else:
                keep = (
                    "planned_count",
                    "eligible_count",
                    "attempted",
                    "completed",
                    "failed",
                    "skipped",
                    "deferred",
                    "promoted",
                    "bytes",
                    "bpm_promoted",
                    "key_promoted",
                    "candidates_promoted",
                    "hydrated_tracks",
                    "cached_hydration_reused",
                    "no_match",
                    "match_verified",
                    "match_review_only",
                    "attempts_consumed",
                    "deferred_without_attempt",
                    "attempted_with_deferral",
                )
                parts = [
                    f"{key}={stage_info[key]}"
                    for key in keep
                    if key in stage_info and not isinstance(stage_info[key], (dict, list))
                ]
                print(f"  Stage {stage:<9} selected={stage_info.get('selected', 0)} " + ", ".join(parts))
                if stage_info.get("skip_reason_counts"):
                    print(
                        "    reasons:   "
                        + ", ".join(f"{k}={v}" for k, v in sorted(stage_info["skip_reason_counts"].items()))
                    )
                if stage_info.get("budget"):
                    sb = stage_info["budget"]
                    over = int(sb.get("over_cap_bytes") or 0)
                    print(
                        f"    bytes:     used={sb.get('bytes_used', 0)} "
                        f"remaining={sb.get('remaining_bytes', 0)} of cap {sb.get('total_cap_bytes', 0)}"
                        + (f" (overrun {over} B in the last bounded request)" if over else "")
                    )
                if stage_info.get("deferred_reason_counts"):
                    print(
                        "    deferrals: "
                        + ", ".join(f"{k}={v}" for k, v in sorted(stage_info["deferred_reason_counts"].items()))
                    )
        execution = result.get("execution") or {}
        exec_totals = execution.get("totals") or {}
        if exec_totals:
            print(
                f"  Execution:   requested={exec_totals.get('requested', 0)} "
                f"planned={exec_totals.get('planned', 0)} eligible={exec_totals.get('eligible', 0)} "
                f"attempted={exec_totals.get('attempted', 0)} completed={exec_totals.get('completed', 0)} "
                f"failed={exec_totals.get('failed', 0)} skipped={exec_totals.get('skipped', 0)} "
                f"deferred={exec_totals.get('deferred', 0)}"
            )
        unattempted = execution.get("unattempted") or []
        if unattempted:
            print("  Unattempted: every selected ID that did not run reports why")
            for item in unattempted:
                ident = (
                    short_file_id(item.get("file_id") or "", verbose=verbose)
                    if item.get("file_id")
                    else "(unreported)"
                )
                print(f"    - {ident} [{item.get('stage')}] {item.get('outcome')}: {item.get('reason')}")
        if execution.get("no_op_stages"):
            print(
                "  No-op:       0 attempted in "
                + ", ".join(execution["no_op_stages"])
                + "; every selected ID has an explicit reason above."
            )
        budget = result.get("budget") or {}
        if budget:
            print(
                f"  Byte budget: total={budget.get('max_mib')} MiB "
                f"(effective cap {budget.get('total_cap_bytes')} B) | "
                f"per-file={budget.get('max_file_mib')} MiB "
                f"(effective cap {budget.get('per_file_cap_bytes')} B)"
            )
        print("-" * width)
        if not records:
            print("  No track needs another validation stage in this scope.")
        elif dry_run:
            print("  Planned batch (read-only plan; no stage was executed, nothing was written):")
            for rec in records:
                print(f"  [plan] {short_track_name(rec['name'])} -> pending:{rec['pending_stage']} ({rec['location']})")
                print(render_metadata_line(validation_core.record_display_fields(rec), color=color))
        else:
            print("  Per-track result (metadata line is resolved evidence, never a candidate guess):")
            for idx, rec in enumerate(records, 1):
                status = rec["verdict"]
                if rec["verdict_reason"] not in ("core_fields_resolved",):
                    status = f"{status} ({rec['verdict_reason']})"
                print(f"  [{idx}/{len(records)}] {short_track_name(rec['name'])} -> {status} ({rec['location']})")
                print(render_metadata_line(validation_core.record_display_fields(rec), color=color))
            if result.get("interrupted"):
                print("  [!] Interrupted by user (Ctrl+C). Per-track validation checkpoints saved; re-run with --resume.")
        print()

    secrets = config.known_secrets()
    rows = validation_core.validation_export_rows(records, verbose=verbose)
    execution_payload = result.get("execution") or {}
    if execution_payload and not verbose:
        execution_payload = {
            **execution_payload,
            "unattempted": [
                {**item, "file_id": short_file_id(item.get("file_id"))}
                if item.get("file_id")
                else item
                for item in execution_payload.get("unattempted") or []
            ],
        }
    payload: Dict[str, Any] = {
        "schema": "v2.1.0_full_library_validation",
        "validation_version": result["validation_version"],
        "mode": result["mode"],
        "scope": scope,
        "run_id": result.get("run_id"),
        "selection": (result.get("plan_before") or {}).get("selection"),
        "batch": result["batch"],
        "budget": result.get("budget"),
        "execution": execution_payload,
        "aggregate": result.get("aggregate"),
        "stages": result["stages"],
        "plan_before": result["plan_before"],
        "plan_after": result.get("plan_after"),
        "records": records,
        "counting_semantics": {
            "verdict": (
                "verified requires engine evidence at the current file version meeting the HIGH/MEDIUM "
                "acceptance rule; held_review and review_partial are never counted as verified"
            ),
            "pending": "a runnable engine stage remains for the track",
            "pending_stage": "the next stage only; it is not an attempt until the stage runs",
            "excluded": "quarantined, stale, unmapped or unauthorized-root membership; excluded records are not completion",
            "legacy_fields": "manual/imported/embedded values are reported as unverified provenance, never as verification",
        },
        "limitations": [
            "No Google Sheets write, Drive move, rename or deletion is performed by this command.",
            "proposed_destination remains empty: routing previews stay in 'musicvault preview' / 'move-plan'.",
            "A bounded batch validates only the selected tracks; library completion requires repeated bounded runs.",
        ],
    }
    if export_json:
        export_safe_json(export_json, payload, secrets)
        print(f"[✓] Exported validation JSON to {export_json}")
    if export_csv and rows:
        export_safe_csv(export_csv, validation_core.VALIDATION_CSV_FIELDS, rows, secrets)
        print(f"[✓] Exported validation CSV to {export_csv}")
    return result


def run_diagnose(
    config: Config,
    db: Database,
    *,
    file_ids: Optional[List[str]] = None,
    names: Optional[List[str]] = None,
    verbose: bool = False,
    quiet: bool = False,
    export_json: Optional[Path] = None,
    export_csv: Optional[Path] = None,
) -> Dict[str, Any]:
    """Read-only diagnostic for exact stable file IDs (or exact filename discovery).

    Contract: selects only the requested IDs, never schedules research/hydration/acoustic work,
    never downloads audio, never contacts a provider, never mutates the database, and never expands
    scope. Ambiguous names and unknown IDs fail safely before any output is exported.
    """
    from ..core import validation as validation_core
    from ..core.progress import render_metadata_line, should_use_color, short_track_name

    all_tracks = db.get_all_tracks(live_only=False)
    known_ids = {t.file_id for t in all_tracks}
    requested: List[str] = []
    for fid in file_ids or []:
        value = str(fid).strip()
        if value and value not in requested:
            requested.append(value)

    resolution_errors: List[str] = []
    if names:
        by_name: Dict[str, List[str]] = {}
        for track in all_tracks:
            keys = {
                track.name.strip().casefold(),
                f"{track.metadata.artist} - {track.metadata.title}".strip(" -\t").casefold(),
            }
            for key in keys:
                if key:
                    by_name.setdefault(key, [])
                    if track.file_id not in by_name[key]:
                        by_name[key].append(track.file_id)
        for name in names:
            key = str(name).strip().casefold()
            matches = by_name.get(key) or []
            if not matches:
                resolution_errors.append(f"name_not_found:{name}")
            elif len(matches) > 1:
                resolution_errors.append(f"ambiguous_name:{name}:{len(matches)}_matches")
            else:
                if matches[0] not in requested:
                    requested.append(matches[0])

    unknown = [fid for fid in requested if fid not in known_ids]
    if unknown or resolution_errors or not requested:
        for message in resolution_errors:
            print(f"[✗] {message}")
        for fid in unknown:
            print(f"[✗] file_id_not_found:{short_file_id(fid, verbose=verbose)}")
        if not requested:
            print("[✗] diagnose requires at least one exact --file-id or --name.")
        print("[i] Nothing was scheduled, contacted or written.")
        return {
            "schema": "v2.1.0_targeted_diagnostic",
            "mode": "error",
            "errors": resolution_errors + [f"file_id_not_found:{fid}" for fid in unknown],
            "network_requests": 0,
            "db_mutations": 0,
        }

    plan = validation_core.plan_validation(db, config, scope="library", sample_limit=0)
    by_id = {r["file_id"]: r for r in plan["records"]}
    tracks_by_id = {t.file_id: t for t in all_tracks}
    records = [by_id[fid] for fid in requested if fid in by_id]
    for rec in records:
        candidates = db.get_candidates(rec["file_id"], include_stale=False)
        evidence_rows = validation_core.candidate_evidence_summary(candidates)
        rec["hold_reason"] = rec.get("verdict_reason") or ""
        track = tracks_by_id.get(rec["file_id"])
        try:
            raw_audit = json.loads(getattr(track, "provider_calls_json", "") or "{}")
        except (TypeError, ValueError):
            raw_audit = {}
        provider_audit: Dict[str, Any] = {}
        if isinstance(raw_audit, dict):
            for provider_name, entry in raw_audit.items():
                if provider_name == "_meta" or not isinstance(entry, dict):
                    continue
                provider_audit[str(provider_name)] = {
                    key: entry.get(key)
                    for key in (
                        "status",
                        "lookup_result",
                        "lookup_provenance",
                        "lookup_detail",
                        "error_kind",
                        "http",
                        "matches",
                        "from_cache",
                        "request_made",
                        "actual_calls",
                        "cache_hits",
                        "skipped_calls",
                        "lookup_completed",
                        "retryable",
                        "retry_until_utc",
                        "waiting_on",
                        "query_artist",
                        "query_title",
                        "query_isrc",
                    )
                }
        rec["provider_audit"] = provider_audit
        rec["candidate_evidence"] = evidence_rows
        rec["candidate_evidence_count"] = len(candidates)
        rec["candidate_evidence_truncated"] = len(candidates) > len(evidence_rows)
        rec["candidate_rejected"] = [
            {
                "provider": row["provider"],
                "title": row["title"],
                "verification": row["verification"],
                "reason": row["rejected_reason"],
            }
            for row in evidence_rows
            if row["rejected_reason"]
        ]

    if not quiet:
        width = min(get_terminal_width(), 78)
        print("\n" + "=" * width)
        print(f"  TARGETED DIAGNOSTIC — v{__version__} (read-only; 0 network calls, 0 DB writes)")
        print("=" * width)
        print(f"  Selected:    {len(records)} exact stable file ID(s) of {len(all_tracks)} stored record(s)")
        color = should_use_color()
        for idx, rec in enumerate(records, 1):
            status = rec["verdict"]
            if rec["verdict_reason"] not in ("core_fields_resolved",):
                status = f"{status} ({rec['verdict_reason']})"
            print(f"  [{idx}/{len(records)}] {short_track_name(rec['name'])} -> {status} ({rec['location']})")
            if not quiet:
                print(render_metadata_line(validation_core.record_display_fields(rec), color=color))
            evidence = rec.get("acoustic_evidence") or {}
            print(
                f"      acoustic={evidence.get('currency', 'unknown')} "
                f"analyzer={evidence.get('analyzer_version') or 'none'} "
                f"(current {evidence.get('current_analyzer_version', '')})"
            )
            print(
                f"      parent_route={str(rec.get('parent_route_eligible')).lower()} "
                f"({rec.get('parent_route_reason', '')}) | hdrr={ (rec.get('hdrr_lookup') or {}).get('result', 'unknown') }"
            )
            actions = rec.get("field_actions") or {}
            print(
                "      actions: "
                + " | ".join(
                    f"{name}={info.get('action')}({info.get('reason')})"
                    for name, info in actions.items()
                )
            )
        print()

    rows = validation_core.validation_export_rows(records, verbose=verbose)
    payload: Dict[str, Any] = {
        "schema": "v2.1.0_targeted_diagnostic",
        "mode": "read_only",
        "validation_version": validation_core.VALIDATION_VERSION,
        "selection": {"file_ids": requested, "count": len(records)},
        "network_requests": 0,
        "db_mutations": 0,
        "stage_scheduling": "none",
        "records": records,
        "summary": plan["summary"],
        "limitations": [
            "This command never schedules research, hydration or acoustic work and never contacts a provider.",
            "Exact stable file IDs only; ambiguous names fail instead of guessing.",
            "A diagnostic finding is not a verification, a write authorization or a move.",
        ],
    }
    if export_json:
        export_safe_json(export_json, payload, config.known_secrets())
        print(f"[✓] Exported targeted diagnostic JSON to {export_json}")
    if export_csv and rows:
        export_safe_csv(export_csv, validation_core.VALIDATION_CSV_FIELDS, rows, config.known_secrets())
        print(f"[✓] Exported targeted diagnostic CSV to {export_csv}")
    return payload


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


@progress_operation("Library preview", operation_name="preview")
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
    if sm.get("stale_acoustic_key_fields_skipped"):
        print(
            f"  Stale acoustic keys:        {sm['stale_acoustic_key_fields_skipped']} candidate(s) written as BPM-only; "
            "key awaits targeted 2.2.0 reanalysis"
        )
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


@progress_operation("Acoustic analysis", operation_name="acoustic")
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

    def _on_acoustic(index: int, total: int, track: Any, result: Any) -> None:
        live = live_progress.current()
        if live is None:
            return
        if live.total != total:
            live.set_total(total)
        status = str(getattr(result, "status", "") or "").lower()
        failed = status not in ("completed", "ok", "success", "")
        live.item(
            getattr(track, "name", "") or str(getattr(result, "file_id", "") or ""),
            counters={"failed": 1} if failed else {"recovered": 1},
        )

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
            progress_callback=_on_acoustic,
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
        f"  Planned/eligible:     planned={summary.get('planned_count', 0)} | "
        f"eligible={summary.get('eligible_count', 0)} | completed={summary.get('completed', 0)} | "
        f"failed={summary.get('failed', 0)} | skipped={summary.get('skipped', 0)} | "
        f"deferred={summary.get('deferred', 0)}"
    )
    skip_reasons = summary.get("skip_reason_counts") or {}
    if skip_reasons:
        print("  Reasons:              " + ", ".join(f"{k}={v}" for k, v in sorted(skip_reasons.items())))
    if summary.get("planned_count") and not summary.get("attempted"):
        print("  No-op:                every planned ID is skipped or deferred with an explicit reason above.")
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
    currency = analyses.get("by_currency") or {}
    if currency:
        print(
            "  Evidence currency:          "
            + " | ".join(
                f"{name}={currency.get(name, 0)}"
                for name in ("current", "stale_analyzer", "stale_content", "failed", "missing")
            )
        )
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
    route = plan.get("parent_route_preview") or {}
    route_counts = route.get("counts") or {}
    print(
        f"  Parent-only proposals:      {route_counts.get('eligible', 0)} "
        f"(subgenre review outstanding={route_counts.get('subgenre_review_outstanding', 0)}, "
        f"held destination={route_counts.get('held_destination', 0)})"
    )
    print("  [!] Parent-only proposals are read-only and never fully verified or move-authorized.")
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


def run_subgenre_sync(
    config: Config,
    db: Database,
    *,
    apply: bool = False,
    approval_hash: str = "",
    export_json: Optional[Path] = None,
    journal_path: Optional[Path] = None,
    validation_json: Optional[Path] = None,
    sheets_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """Preview (default) or apply explicit user subgenre selections from the Tracks sheet.

    Reads the sheet and the local decision store only. The preview performs no write; an apply is
    refused unless it carries the exact preview hash, the deployment switch is enabled and a journal
    path is available. Tracks cell writes are never attempted here, so a partial remote write is
    impossible and the report says so explicitly.
    """
    from ..core.subgenre_sync import (
        apply_subgenre_sync,
        build_subgenre_validation_request,
        plan_subgenre_sync,
    )
    from ..services.sheets import SheetsService, _col_letter, validate_and_index_tracks_sheet

    ro_sh = sheets_override
    if ro_sh is None:
        creds = GoogleAuthManager(config).get_credentials()
        if not creds:
            raise RuntimeError("Google authentication is required for subgenre-sync.")
        ro_sh = SheetsService(creds)

    header_row = ro_sh.fetch_header_row(config.sheet_id, "Tracks!1:1")
    last_col = _col_letter(max(27, len(header_row)))
    raw_rows = ro_sh.fetch_master_rows(config.sheet_id, f"Tracks!A2:{last_col}")
    index = validate_and_index_tracks_sheet(header_row, raw_rows)
    if not index.schema_valid:
        raise RuntimeError(f"Tracks schema is not sync-compatible: {index.schema_error}")

    plan = plan_subgenre_sync(
        db,
        config,
        headers=header_row,
        data_rows=raw_rows,
        unique_rows_by_id=index.unique_rows_by_id,
        duplicate_ids=index.duplicate_ids,
        missing_id_rows=index.missing_id_rows,
    )
    print("\n=== SUBGENRE SYNC (preview only unless --apply) ===")
    print(f"  Rows indexed:               {len(index.unique_rows_by_id)}")
    print(f"  User cells present:         {plan['counts']['rows_with_user_value']}")
    print(
        f"  Changes / confirmations:    {plan['counts']['changes']} / "
        f"{plan['counts']['confirmations']}"
    )
    print(f"  Holds:                      {plan['counts']['holds']}")
    print(f"  Preview hash:               {plan['preview_hash']}")
    for hold in plan["holds"]:
        print(f"  [!] row {hold.get('row')}: {hold.get('action')} - {hold.get('reason')}")
    for change in plan["changes"]:
        print(
            f"  [~] row {change['row']} {change['artist']} - {change['title']}: "
            f"{change['accepted_subgenre'] or '(none)'} -> {change['new_subgenre']} "
            f"[{change['action']}]"
        )
    if plan["proposed_headers_missing"]:
        print(
            "  [i] Additive columns to add (never replaces existing columns): "
            + ", ".join(plan["proposed_headers_missing"])
        )
        print(f"      Append header row: {plan['header_append_plan']}")

    if validation_json is not None:
        user_col = (plan["columns"] or {}).get("user_subgenre_col")
        real_sheet_id: Optional[int] = None
        try:
            from ..core.sheet_setup import resolve_tracks_sheet_id

            resolved = resolve_tracks_sheet_id(_spreadsheet_metadata(ro_sh, config.sheet_id))
            if resolved.get("ok"):
                real_sheet_id = int(resolved["sheet_id"])
        except Exception:
            real_sheet_id = None
        setup = {
            "sheet": "Tracks",
            "header": "User Subgenre",
            "column_index": user_col,
            "column_letter": _col_letter(int(user_col)) if user_col is not None else None,
            "allowed_values": plan["validation"]["flat_allowed_values"],
            "sheet_id": real_sheet_id,
            "request_template": (
                build_subgenre_validation_request(
                    sheet_id=real_sheet_id, column_index=int(user_col)
                )
                if user_col is not None and real_sheet_id is not None
                else None
            ),
            "note": (
                "The numeric Tracks sheetId is read from spreadsheet metadata; a template is only "
                "emitted when that id resolves (never the placeholder 0). "
                + plan["validation"]["limitation"]
            ),
        }
        export_safe_json(validation_json, setup, config.known_secrets())
        print(f"[\u2713] Wrote dropdown setup template to {validation_json}")

    payload: Dict[str, Any] = plan
    if apply:
        result = apply_subgenre_sync(
            db,
            config,
            plan,
            approval_hash=approval_hash,
            journal_path=str(journal_path) if journal_path else "",
            allow_writes=False,
        )
        payload = {"plan": plan, "apply": result}
        if not result.get("applied"):
            print(f"  [\u2717] Apply refused: {result.get('refused')} - {result.get('detail', '')}")
        else:
            print(f"  [\u2713] Applied {result['applied_count']} confirmed selection(s) as USER_LOCKED")
            print(f"      Sheet cells: {result['sheet']['state']}")
            print(f"      Journal: {result.get('journal')}")
    if export_json is not None:
        export_safe_json(export_json, payload, config.known_secrets())
        print(f"[\u2713] Exported subgenre-sync plan to {export_json}")
    return payload


def _spreadsheet_metadata(sheets: Any, spreadsheet_id: str) -> Dict[str, Any]:
    """Read spreadsheet metadata through either the read-only or controlled wrapper."""
    if hasattr(sheets, "get_spreadsheet_metadata"):
        return sheets.get_spreadsheet_metadata(spreadsheet_id)
    return (
        sheets.service.spreadsheets()
        .get(
            spreadsheetId=spreadsheet_id,
            fields=(
                "properties(title),sheets(properties(sheetId,title,index,"
                "gridProperties(rowCount,columnCount)))"
            ),
        )
        .execute(num_retries=3)
    )


def run_manual_classify(
    config: Config,
    db: Database,
    *,
    file_ids: Optional[List[str]] = None,
    ids_file: str = "",
    owner_taxonomy_policy: Optional[str] = None,
    apply: bool = False,
    approval_hash: str = "",
    journal_path: Optional[Path] = None,
    export_json: Optional[Path] = None,
    sheets_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """Preview (default) or apply explicit User Genre + User Subgenre selections."""
    from ..core.manual_classify import (
        apply_manual_classification,
        plan_manual_classification,
    )
    from ..services.sheets import SheetsService, _col_letter, validate_and_index_tracks_sheet

    ro_sh = sheets_override
    if ro_sh is None:
        creds = GoogleAuthManager(config).get_credentials()
        if not creds:
            raise RuntimeError("Google authentication is required for manual-classify.")
        ro_sh = SheetsService(creds)

    header_row = ro_sh.fetch_header_row(config.sheet_id, "Tracks!1:1")
    last_col = _col_letter(max(27, len(header_row)))
    raw_rows = ro_sh.fetch_master_rows(config.sheet_id, f"Tracks!A2:{last_col}")
    index = validate_and_index_tracks_sheet(header_row, raw_rows)
    if not index.schema_valid:
        raise RuntimeError(f"Tracks schema is not classification-compatible: {index.schema_error}")

    wanted = _load_exact_ids(file_ids, ids_file)
    plan = plan_manual_classification(
        db,
        config,
        headers=header_row,
        data_rows=raw_rows,
        unique_rows_by_id=index.unique_rows_by_id,
        duplicate_ids=index.duplicate_ids,
        missing_id_rows=index.missing_id_rows,
        file_ids=wanted if (file_ids or ids_file) else None,
        owner_taxonomy_policy=owner_taxonomy_policy,
    )
    print("\n=== MANUAL CLASSIFICATION (preview only unless --apply) ===")
    print(f"  Rows indexed:               {len(index.unique_rows_by_id)}")
    if plan.get("allowlist_file_ids") is not None:
        print(f"  Exact ID allowlist:         {len(plan['allowlist_file_ids'])} ID(s)")
        print(
            f"  Other pending rows skipped: "
            f"{plan['counts'].get('skipped_unselected_intent_rows', 0)}"
        )
    print(f"  Rows with user intent:      {plan['counts']['rows_with_intent']}")
    print(
        f"  Parent changes / pairs:     {plan['counts']['parent_changes']} / "
        f"{plan['counts']['pair_changes']}"
    )
    print(f"  Subgenre-only changes:      {plan['counts']['changes']}")
    print(f"  Holds:                      {plan['counts']['holds']}")
    print(f"  Preview hash:               {plan['preview_hash']}")
    for hold in plan["holds"]:
        print(f"  [!] row {hold.get('row')}: {hold.get('action')} - {hold.get('reason')}")
    for change in plan["changes"]:
        print(
            f"  [~] row {change['row']} {change['artist']} - {change['title']}: "
            f"{change.get('accepted_parent') or '(none)'}/{change.get('accepted_subgenre') or '(none)'}"
            f" -> {change.get('new_parent') or '(none)'}/{change.get('new_subgenre') or '(none)'}"
            f" [{change['action']}] -> {change['destination_preview']['path'] or '(no route)'}"
        )
    if plan["missing_headers"]:
        print(
            "  [i] Additive columns not yet installed: "
            + ", ".join(plan["missing_headers"])
        )
        print("      Run `musicvault sheet-setup` to preview their exact safe positions.")

    payload: Dict[str, Any] = plan
    if apply:
        result = apply_manual_classification(
            db,
            config,
            plan,
            approval_hash=approval_hash,
            journal_path=str(journal_path) if journal_path else "",
        )
        payload = {"plan": plan, "apply": result}
        if not result.get("applied"):
            print(f"  [\u2717] Apply refused: {result.get('refused')} - {result.get('detail', '')}")
        else:
            print(f"  [\u2713] Applied {result['applied_count']} USER_LOCKED field(s)")
            print(f"      Sheet cells: {result['sheet']['state']}")
            print(f"      Journal: {result.get('journal')}")
    if export_json is not None:
        export_safe_json(export_json, payload, config.known_secrets())
        print(f"[\u2713] Exported manual-classification report to {export_json}")
    return payload


def run_manual_subgenre_confirmation(
    config: Config,
    db: Database,
    *,
    file_ids: Optional[List[str]] = None,
    subgenre: str = "",
    apply: bool = False,
    approval_hash: str = "",
    journal_path: Optional[Path] = None,
    export_json: Optional[Path] = None,
) -> Dict[str, Any]:
    """Preview (default) or apply an explicit manual subgenre confirmation.

    This is the general operator workflow for retaining or replacing a subgenre. It never
    hardcodes a production file ID, writes only a USER_LOCKED subgenre decision, leaves the parent
    genre and every unrelated field untouched, and never writes a Sheet cell or moves a file.
    """
    from ..core.manual_classify import (
        apply_manual_subgenre_confirmation,
        plan_manual_subgenre_confirmation,
    )

    confirmations = [(str(fid).strip(), str(subgenre).strip()) for fid in (file_ids or []) if str(fid).strip()]
    if not confirmations:
        raise RuntimeError("At least one exact --file-id is required for a subgenre confirmation.")
    plan = plan_manual_subgenre_confirmation(db, confirmations, config=config)
    print("\n=== MANUAL SUBGENRE CONFIRMATION (preview only unless --apply) ===")
    print(f"  Subgenre:                   {subgenre}")
    print(f"  Changes / holds:            {plan.get('counts', {}).get('changes', 0)} / {plan.get('counts', {}).get('holds', 0)}")
    print(f"  Preview hash:               {plan.get('preview_hash')}")
    for change in plan.get("changes") or []:
        print(
            f"  [~] {change.get('file_id')}: {change.get('current_subgenre') or '(none)'} -> "
            f"{change.get('new_subgenre')} (parent {change.get('parent') or '(none)'})"
        )
    for hold in plan.get("holds") or []:
        print(f"  [!] {hold.get('file_id')}: {hold.get('reason')} - {hold.get('detail', '')}")
    payload: Dict[str, Any] = plan
    if apply:
        result = apply_manual_subgenre_confirmation(
            db,
            config,
            plan,
            approval_hash=approval_hash,
            journal_path=str(journal_path) if journal_path else "",
        )
        payload = {"plan": plan, "apply": result}
        if not result.get("applied"):
            print(f"  [\u2717] Apply refused: {result.get('refused')} - {result.get('detail', '')}")
        else:
            print(f"  [\u2713] Locked {result.get('applied_count', 0)} subgenre decision(s)")
            print("      Only subgenre was written; genre and unrelated fields are unchanged.")
            print(f"      Journal: {result.get('journal')}")
    if export_json is not None:
        export_safe_json(export_json, payload, config.known_secrets())
        print(f"[\u2713] Exported subgenre confirmation report to {export_json}")
    return payload


def run_manual_parent_confirmation(
    config: Config,
    db: Database,
    *,
    file_ids: Optional[List[str]] = None,
    genre: str = "",
    expected_before_genre: str = "",
    expected_sheet_row: int = 0,
    owner_taxonomy_policy: Optional[str] = None,
    check_sheet: bool = True,
    apply: bool = False,
    approval_hash: str = "",
    journal_path: Optional[Path] = None,
    export_json: Optional[Path] = None,
    sheets_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """Preview (default) or apply a narrow exact-ID parent genre confirmation.

    Reads the live Tracks sheet by default to verify the exact row and current Genre/User Genre
    before-value, never silently applies other pending manual Sheet choices, preserves original
    provider evidence, writes only ``USER_LOCKED`` ``genre`` for the allowlisted IDs, and never
    writes Sheet cells or moves Drive files.
    """
    from ..core.manual_classify import (
        apply_manual_parent_confirmation,
        plan_manual_parent_confirmation,
    )
    from ..services.sheets import SheetsService, _col_letter, validate_and_index_tracks_sheet

    wanted = [str(fid).strip() for fid in (file_ids or []) if str(fid).strip()]
    if not wanted:
        raise RuntimeError("At least one exact --file-id is required for manual-parent-confirm.")
    headers = None
    raw_rows = None
    unique_rows_by_id = None
    if check_sheet:
        ro_sh = sheets_override
        if ro_sh is None:
            creds = GoogleAuthManager(config).get_credentials()
            if not creds:
                raise RuntimeError(
                    "Google authentication is required to verify the exact Tracks row and "
                    "before-value for manual-parent-confirm."
                )
            ro_sh = SheetsService(creds)
        headers = ro_sh.fetch_header_row(config.sheet_id, "Tracks!1:1")
        last_col = _col_letter(max(27, len(headers)))
        raw_rows = ro_sh.fetch_master_rows(config.sheet_id, f"Tracks!A2:{last_col}")
        index = validate_and_index_tracks_sheet(headers, raw_rows)
        if not index.schema_valid:
            raise RuntimeError(f"Tracks schema is not classification-compatible: {index.schema_error}")
        unique_rows_by_id = index.unique_rows_by_id

    confirmations = [
        {
            "file_id": fid,
            "genre": str(genre).strip(),
            "expected_before_genre": str(expected_before_genre or "").strip(),
            "expected_sheet_row": int(expected_sheet_row or 0),
        }
        for fid in wanted
    ]
    plan = plan_manual_parent_confirmation(
        db,
        confirmations,
        config=config,
        headers=headers,
        data_rows=raw_rows,
        unique_rows_by_id=unique_rows_by_id,
        allowlist_file_ids=wanted,
        owner_taxonomy_policy=owner_taxonomy_policy,
    )
    print("\n=== MANUAL PARENT CONFIRMATION (preview only unless --apply) ===")
    print(f"  Allowlisted file IDs:       {len(wanted)}")
    print(f"  Target parent genre:        {genre}")
    print(f"  Tracks sheet verified:      {'yes' if plan.get('sheet_checked') else 'no'}")
    print(
        f"  Changes / holds:            {plan.get('counts', {}).get('changes', 0)} / "
        f"{plan.get('counts', {}).get('held', 0)}"
    )
    print(f"  Preview hash:               {plan.get('preview_hash')}")
    for change in plan.get("changes") or []:
        row_info = f"row {change.get('sheet_row')}" if change.get("sheet_row") else "sheet=n/a"
        print(
            f"  [~] {change.get('file_id')} ({row_info}): "
            f"db={change.get('previous_genre') or '(none)'} "
            f"sheet={change.get('sheet_genre_before') or '(none)'} "
            f"-> {change.get('new_parent')} "
            f"[preview: {(change.get('destination_preview') or {}).get('path') or '(none)'}]"
        )
    for hold in plan.get("holds") or []:
        print(f"  [!] {hold.get('file_id')}: {hold.get('reason')} - {hold.get('detail', '')}")
    payload: Dict[str, Any] = plan
    if apply:
        result = apply_manual_parent_confirmation(
            db,
            config,
            plan,
            approval_hash=approval_hash,
            journal_path=str(journal_path) if journal_path else "",
        )
        payload = {"plan": plan, "apply": result}
        if not result.get("applied"):
            print(f"  [\u2717] Apply refused: {result.get('refused')} - {result.get('detail', '')}")
        else:
            print(f"  [\u2713] Locked {result.get('applied_count', 0)} USER_LOCKED parent genre decision(s)")
            print("      Original provider evidence, other IDs, Sheet cells and Drive files are untouched.")
            print(f"      Journal: {result.get('journal')}")
    if export_json is not None:
        export_safe_json(export_json, payload, config.known_secrets())
        print(f"[\u2713] Exported parent confirmation report to {export_json}")
    return payload


def run_metadata_report(
    config: Config,
    db: Database,
    *,
    scope: str = "all",
    file_ids: Optional[List[str]] = None,
    export_json: Optional[Path] = None,
) -> Dict[str, Any]:
    """Read-only field-level reconciliation across audit, recovery and routing stages."""
    from ..core.metadata_reconciliation import build_metadata_reconciliation

    report = build_metadata_reconciliation(db, config, scope=scope, file_ids=file_ids or None)
    print("\n=== METADATA RECONCILIATION (READ-ONLY) ===")
    print(f"  Scope / records:            {report['scope']} / {report['records_evaluated']}")
    for name in ("genre", "subgenre", "bpm", "key"):
        item = report["fields"][name]
        print(
            f"  {name:<9} accepted={item['accepted_resolved']} locked={item['retained_user_lock']} "
            f"provisional={item['provisional']} conflict={item['conflicting']} "
            f"missing={item['missing']} write_ready={item['write_ready']}"
        )
    print(
        f"  Routing ready / blocked:    {report['classification']['routing_ready']} / "
        f"{report['classification']['routing_blocked']}"
    )
    key_rec = report["key_reconciliation"]
    print(
        f"  Audit-resolved keys / recovery verified: "
        f"{key_rec['audit_resolved']} / {key_rec['recovery_verified_or_locked']}"
    )
    print("  Key cross-tab:")
    for bucket, count in key_rec["cross_tab"].items():
        print(f"    {bucket}: {count}")
    print("  [i] Different stages may count differently; see key_reconciliation.explanations in the export.")
    if export_json is not None:
        export_safe_json(export_json, report, config.known_secrets())
        print(f"[\u2713] Exported metadata reconciliation to {export_json}")
    return report


def run_sheet_setup(
    config: Config,
    *,
    apply: bool = False,
    approval_hash: str = "",
    journal_path: Optional[Path] = None,
    export_json: Optional[Path] = None,
    sheets_override: Optional[Any] = None,
    include_key_columns: bool = False,
) -> Dict[str, Any]:
    """Preview (default) or apply the additive manual-classification columns."""
    from ..core.sheet_setup import (
        apply_sheet_setup,
        plan_sheet_setup,
        read_validation_states,
        resolve_tracks_sheet_id,
    )
    from ..services.sheets import (
        ControlledSheetsService,
        SheetsService,
        _col_letter,
    )

    read_svc = sheets_override
    if read_svc is None:
        creds = GoogleAuthManager(config).get_credentials()
        if not creds:
            raise RuntimeError("Google authentication is required for sheet-setup.")
        read_svc = SheetsService(creds)

    metadata = _spreadsheet_metadata(read_svc, config.sheet_id)
    header_row = read_svc.fetch_header_row(config.sheet_id, "Tracks!1:1")
    resolved_preview = resolve_tracks_sheet_id(metadata)
    grid_columns = int((resolved_preview.get("grid") or {}).get("columnCount") or 0)
    # Never ask for a column the grid does not have: a narrow grid must preview, not crash.
    data_columns = max(27, len(header_row))
    if grid_columns > 0:
        data_columns = min(data_columns, grid_columns)
    raw_rows = (
        read_svc.fetch_master_rows(config.sheet_id, f"Tracks!A2:{_col_letter(data_columns)}")
        if data_columns > 0
        else []
    )
    validation_read = read_validation_states(
        read_svc, config.sheet_id, metadata, header_row, include_key_columns=include_key_columns
    )
    plan = plan_sheet_setup(
        spreadsheet_id=config.sheet_id,
        metadata=metadata,
        headers=header_row,
        data_rows=raw_rows,
        validation_states=validation_read.get("states") or {},
        validation_error=validation_read.get("error") or "",
        include_key_columns=include_key_columns,
    )
    print("\n=== TRACKS COLUMN SETUP (preview only unless --apply) ===")
    print(f"  Numeric Tracks sheetId:     {plan['sheet_id']} ({'resolved' if plan['sheet_id_ok'] else 'HOLD'})")
    print(
        f"  Headers already present:    {len(plan['headers_present'])} / "
        f"{12 if include_key_columns else 8}"
    )
    print("  Missing headers:            " + (", ".join(plan['missing_headers']) or "(none)"))
    print(f"  Holds:                      {plan['hold_count']}")
    print(f"  Preview fingerprint:        {plan['fingerprint']}")
    if plan["writes"]:
        print(f"  Grid:                       {plan['grid']['current_column_count']} -> "
              f"{plan['grid']['required_column_count']} columns")
        for write in plan["writes"]:
            state = "new column" if write.get("in_current_grid") is False else "blank in-grid cell"
            print(f"  [~] {write['range']} = {write['value']!r} ({state})")
        operations = " -> ".join(
            request["type"] for request in (plan.get("apply_preview") or {}).get("requests", [])
        )
        print(f"  Apply plan:                 1 atomic batchUpdate ({operations})")
        print("                              data rows, formulas, formatting and validations: NO")
        print("                              no lock: concurrent edits are detected by read-back, not prevented")
    dropdowns = (plan.get("validation_preview") or {}).get("requests") or []
    if dropdowns:
        print("  Dropdowns (installed by apply in the same atomic batch):")
        for item in dropdowns:
            print(
                f"    {item['header']}: {item['a1_range'].split('!', 1)[-1]} "
                f"[{item.get('state', 'unverified')}] {len(item.get('values') or [])} value(s)"
                f" rows {item.get('rows_verified', 0)}/{item.get('rows_expected', 0)}"
                f" in {item.get('chunks', 0)} chunk(s)"
                + (
                    f" error={item.get('error_category')}"
                    if item.get("error_category")
                    else ""
                )
            )
        if not plan.get("validation_setup_complete"):
            print("    some rules are missing or unverified; apply installs only the missing ones")
    for hold in plan["holds"]:
        print(f"  [!] {hold.get('action')}: {hold.get('reason')}")
    if plan["already_set_up"]:
        print("  [\u2713] All owned headers are present; applying is a no-op.")

    payload: Dict[str, Any] = plan
    if apply:
        write_svc = sheets_override
        if write_svc is None or not all(
            hasattr(write_svc, name) for name in ("read_values", "batch_update")
        ):
            creds = GoogleAuthManager(config).get_credentials()
            if not creds:
                raise RuntimeError("Google authentication is required to apply sheet-setup.")
            write_svc = ControlledSheetsService(creds)
        result = apply_sheet_setup(
            write_svc,
            config,
            plan,
            approval_hash=approval_hash,
            journal_path=str(journal_path) if journal_path else "",
            include_key_columns=include_key_columns,
        )
        payload = {"plan": plan, "apply": result}
        if not result.get("applied"):
            status = str(result.get("status") or "refused")
            label = "Apply incomplete" if status in ("partial", "unknown") else "Apply refused"
            print(f"  [\u2717] {label}: {result.get('refused')} - {result.get('detail', '')}")
            if result.get("observed"):
                print(f"      Observed: {result['observed']}")
            print(f"      Journal: {result.get('journal', '')}")
        else:
            print(f"  [\u2713] Setup status: {result.get('status')} ({result.get('writes', 0)} cell write(s))")
            observed = result.get("observed") or {}
            if observed:
                print(f"      Grid after read-back: {observed.get('grid_after')} columns; "
                      f"headers verified: {observed.get('headers_written')}")
                print(
                    f"      Dropdown rules written/verified: {result.get('validation_writes', 0)} / "
                    f"{bool(result.get('validation_installed'))}"
                )
            print(f"      Journal: {result.get('journal', '')}")
    if export_json is not None:
        export_safe_json(export_json, payload, config.known_secrets())
        print(f"[\u2713] Exported Tracks setup report to {export_json}")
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


def run_benchmark_key(
    config: Config,
    *,
    labels_path: Path,
    measurements_path: Path,
    export_json: Optional[Path] = None,
    export_csv: Optional[Path] = None,
    quiet: bool = False,
) -> Dict[str, Any]:
    """Score existing raw acoustic measurements against independent reference labels (offline)."""
    import csv

    from ..core.key_benchmark import extract_measurements, parse_label_rows, score_benchmark

    label_rows: List[Dict[str, Any]] = []
    measurements_payload: Dict[str, Any] = {}
    errors: List[str] = []
    try:
        with Path(labels_path).open("r", encoding="utf-8-sig", newline="") as fh:
            label_rows = [dict(row) for row in csv.DictReader(fh)]
    except OSError as exc:
        errors.append(f"labels_unreadable:{exc}")
    try:
        raw = json.loads(Path(measurements_path).read_text(encoding="utf-8"))
        measurements_payload = raw if isinstance(raw, dict) else {}
    except (OSError, ValueError) as exc:
        errors.append(f"measurements_unreadable:{exc}")

    if errors:
        for message in errors:
            print(f"[✗] {message}")
        print("[i] Nothing was scored, contacted or written.")
        return {"schema": "v2.1.3_key_benchmark", "mode": "error", "errors": errors}

    labels, problems = parse_label_rows(label_rows)
    measurements = extract_measurements(measurements_payload)
    report = score_benchmark(labels, measurements, problems)
    report["mode"] = "offline_scoring"
    report["inputs"] = {"labels": str(labels_path), "measurements": str(measurements_path)}
    report["network_requests"] = 0
    report["db_mutations"] = 0
    report["audio_bytes_downloaded"] = 0

    key = report["key"]
    bpm = report["bpm"]
    prov = report["label_provenance"]

    def _pct(num: Optional[int], den: Optional[int]) -> str:
        if not den:
            return "unmeasured"
        return f"{num}/{den} ({(num or 0) / den * 100:.1f}%)"

    if not quiet:
        print("\n=== KEY / BPM BENCHMARK (offline scoring; 0 network, 0 audio, 0 DB writes) ===")
        print(f"  Labels:            {report['labels']} (provenance declared: {'yes' if prov['declared'] else 'NO'})")
        if prov["sources"]:
            print(f"  Label sources:     {', '.join(prov['sources'])}")
        print(f"  Measured:          {_pct(report['measured'], report['labels'])} coverage")
        print(f"  Key (raw exact):   {_pct(key['raw_exact'], key['raw_measured'])}")
        print(
            f"  Key (accepted):    {_pct(key['accepted_exact'], key['accepted_measured'])} "
            f"| wrong_accepted={key['wrong_accepted']} | unresolved={key['unresolved']}"
        )
        relations = key["relations"]
        print(
            "  Error patterns:    "
            f"relative={relations.get('relative_major_minor', 0)} | "
            f"parallel={relations.get('parallel_major_minor', 0)} | "
            f"other={relations.get('other', 0)}"
        )
        print(
            f"  BPM:               exact={bpm['exact']} | within_1={bpm['within_1']} | "
            f"octave_errors={bpm['octave_errors']}"
        )
        print(f"  Bytes / runtime:   {report['bytes_transferred']} bytes | {report['analysis_ms']:.0f} ms")
        if report["missing_or_not_completed"]:
            print(f"  Missing/incomplete: {', '.join(report['missing_or_not_completed'])}")
        for problem in report["label_problems"]:
            print(f"  [!] label {problem}")
        if not prov["declared"]:
            print("  [!] label_source is missing for at least one reference: accuracy is provisional, not verified.")
        print("  [i] Accuracy is only as independent as the supplied labels; predictions and provider tags are not ground truth.\n")

    secrets = config.known_secrets()
    if export_json:
        export_safe_json(export_json, report, secrets)
        print(f"[✓] Exported benchmark report JSON to {export_json}")
    if export_csv and report["rows"]:
        cols = [
            "file_id", "expected_key", "predicted_key", "key_relation", "key_confidence",
            "accepted_key", "accepted_key_confidence", "expected_bpm", "measured_bpm",
            "bpm_relation", "analyzer_version",
        ]
        export_safe_csv(export_csv, cols, report["rows"], secrets)
        print(f"[✓] Exported benchmark rows CSV to {export_csv}")
    return report


def run_resolve_preview(
    config: Config,
    db: Database,
    *,
    file_ids: Optional[List[str]] = None,
    limit: int = 0,
    verbose: bool = False,
    export_json: Optional[Path] = None,
    export_csv: Optional[Path] = None,
    quiet: bool = False,
) -> Dict[str, Any]:
    """Read-only before/after metadata resolution preview for explicit exact file IDs.

    The *after* decision is not recomputed here: it is the shared record produced by
    ``validation.plan_validation`` (the same object ``diagnose`` renders), so values, confidence,
    reason codes, accepted/rejected evidence and parent resolution are identical by construction.
    Only the *before* (legacy v2.1.2) decision is recomputed, over the same stored candidates.

    Operational gates (research/hydration/acoustic state, scope, verdict) are reported separately
    and never alter the metadata decision.
    """
    from ..core import validation as validation_core
    from ..core.progress import resolve_display_fields_detailed
    from ..core.rules import (
        GENRE_POLICY_LEGACY,
        GENRE_POLICY_VERSION,
        build_track_proposal,
        canonical_evidence,
    )

    all_tracks = db.get_all_tracks(live_only=False)
    by_id = {t.file_id: t for t in all_tracks}
    requested: List[str] = []
    for fid in file_ids or []:
        value = str(fid).strip()
        if value and value not in requested:
            requested.append(value)
    unknown = [fid for fid in requested if fid not in by_id]
    if not requested or unknown:
        for fid in unknown:
            print(f"[✗] file_id_not_found:{short_file_id(fid, verbose=verbose)}")
        if not requested:
            print("[✗] resolve-preview requires at least one exact --file-id.")
        print("[i] Nothing was scheduled, contacted or written.")
        return {
            "schema": "v2.1.4_resolve_preview",
            "mode": "error",
            "errors": [f"file_id_not_found:{fid}" for fid in unknown] or ["no_file_ids"],
            "network_requests": 0,
            "db_mutations": 0,
        }

    if limit and int(limit) > 0:
        requested = requested[: int(limit)]

    # ONE candidate pipeline. `plan_validation` loads stored candidates through the same accessor and
    # filters as `validate`/`diagnose`. Provider disable switches govern *new* research and are
    # deliberately NOT applied to already-stored evidence; applying them here was why SonoVault
    # candidates appeared in diagnose but vanished from the preview's evidence list.
    plan = validation_core.plan_validation(db, config, scope="library", sample_limit=0, file_ids=requested)
    records_by_id = {r["file_id"]: r for r in plan["records"]}
    candidates_map = db.get_candidates_map(requested)
    # This preview is documented as zero-write: keep the default rule in memory only.
    rules = load_artist_rules(
        db=db, config=config, seed_defaults=False, ephemeral_defaults=True
    )
    records: List[Dict[str, Any]] = []
    csv_rows: List[Dict[str, Any]] = []
    field_order = ("bpm", "key", "genre", "subgenre")

    if not quiet:
        print("\n=== OFFLINE METADATA RESOLUTION PREVIEW (read-only; 0 network, 0 audio, 0 DB writes) ===")
        print(f"  Policy: {GENRE_POLICY_LEGACY} (before) -> {GENRE_POLICY_VERSION} (after)")
        print("  Shared decision object: validation.plan_validation (identical to diagnose)\n")

    for idx, fid in enumerate(requested, 1):
        track = by_id[fid]
        candidates = list(candidates_map.get(fid, []))
        rec = records_by_id.get(fid)
        if rec is not None:
            after = validation_core.normalized_decisions(rec.get("fields") or {})
            used = list(rec.get("evidence_used") or [])
            rejected = list(rec.get("evidence_rejected") or [])
            genre_resolution = dict(rec.get("genre_resolution") or {})
            operational = {
                "verdict": rec.get("verdict"),
                "verdict_reason": rec.get("verdict_reason"),
                "scope_state": rec.get("scope_state"),
                "pending_stage": rec.get("pending_stage"),
                "core_fields_ready": rec.get("core_fields_ready"),
                "parent_route_eligible": rec.get("parent_route_eligible"),
                "parent_route_reason": rec.get("parent_route_reason"),
            }
        else:
            # Defensive: a record outside the library scope still gets an honest resolver view, and
            # the operational distinction is explicit rather than hidden.
            display_fields, proposal = resolve_display_fields_detailed(
                track.metadata, candidates, artist_rules=rules, file_id=fid
            )
            as_dict = {
                name: {
                    "value": item.value,
                    "confidence": item.confidence,
                    "state": item.state,
                    "reason": item.reason,
                }
                for name, item in display_fields.items()
            }
            after = validation_core.normalized_decisions(as_dict)
            bundle = canonical_evidence(candidates, proposal) if proposal else {"used": [], "rejected": []}
            used, rejected = bundle["used"], bundle["rejected"]
            genre_resolution = dict((proposal or {}).get("genre_resolution") or {})
            operational = {
                "verdict": "outside_validation_plan",
                "verdict_reason": "not_in_validation_plan",
            }

        legacy = build_track_proposal(
            track.metadata,
            candidates,
            artist_rules=rules,
            file_id=fid,
            genre_policy=GENRE_POLICY_LEGACY,
            hdrr_policy={"mode": "off"},
        )
        legacy_evidence = legacy.get("field_evidence") or {}
        fields: Dict[str, Any] = {}
        for name in field_order:
            before_info = legacy_evidence.get(name) or {}
            before_value = validation_core.normalized_field_value(name, legacy.get(name))
            before_conf = str(before_info.get("confidence") or "").upper()
            before_reason = str(before_info.get("decision_reason") or "")
            after_info = after.get(name) or {}
            changed = (
                (before_value != after_info.get("value"))
                or (before_conf != after_info.get("confidence"))
                or (before_reason != after_info.get("reason"))
            )
            fields[name] = {
                "before_value": before_value,
                "before_confidence": before_conf,
                "before_reason": before_reason,
                "after_value": after_info.get("value") or "",
                "after_confidence": after_info.get("confidence") or "",
                "after_reason": after_info.get("reason") or "",
                "changed": changed,
            }
            csv_rows.append(
                {
                    "file_id": short_file_id(fid, verbose=verbose),
                    "name": track.name,
                    "field": name,
                    **{k: v for k, v in fields[name].items() if k != "changed"},
                    "changed": changed,
                }
            )
        analysis = db.get_acoustic_analysis(fid) or {}
        records.append(
            {
                "file_id": fid,
                "name": track.name,
                "content_version": track.metadata.version,
                "decision_policy": GENRE_POLICY_VERSION,
                "genre_resolution": genre_resolution,
                "fields": fields,
                "changed_fields": [name for name in field_order if fields[name]["changed"]],
                "evidence_used": used,
                "evidence_rejected": rejected,
                "operational_gate": operational,
                "acoustic_raw": {
                    "raw_key": analysis.get("raw_key") or "",
                    "key": analysis.get("key") or "",
                    "key_confidence": analysis.get("key_confidence") or "",
                    "key_reason": analysis.get("key_reason") or "",
                    "analyzer_version": analysis.get("analyzer_version") or "",
                    "content_version": analysis.get("content_version") or "",
                },
                "writes_performed": False,
            }
        )
        if not quiet:
            print(f"  [{idx}/{len(requested)}] {track.name}")
            for name in ("genre", "subgenre", "bpm", "key"):
                info = fields[name]
                marker = "*" if info["changed"] else " "
                print(
                    f"      {marker} {name:8s} {str(info['before_value']) or '-':12s} {info['before_confidence'] or '':6s}"
                    f" -> {str(info['after_value']) or '-':12s} {info['after_confidence'] or '':6s}"
                )
                if info["changed"]:
                    print(f"        after reason: {info['after_reason']}")
            if operational.get("verdict_reason"):
                print(
                    f"        operational gate: {operational.get('verdict')} "
                    f"({operational.get('verdict_reason')})"
                )
    if not quiet:
        print("\n  [i] Preview only: no Sheet values, candidates, acoustic rows or research state were changed.\n")

    payload: Dict[str, Any] = {
        "schema": "v2.1.4_resolve_preview",
        "mode": "read_only",
        "decision_surface": "validation.plan_validation",
        "policy_before": GENRE_POLICY_LEGACY,
        "policy_after": GENRE_POLICY_VERSION,
        "network_requests": 0,
        "db_mutations": 0,
        "audio_bytes_downloaded": 0,
        "selection": {"file_ids": requested, "count": len(records)},
        "records": records,
        "limitations": [
            "Preview only; applying a resolver change still requires the existing authorized write paths.",
            "Before-decisions re-run the v2.1.2 weighted resolver over currently stored candidates.",
            "No provider, audio or research request is made; missing evidence is not re-fetched.",
            "Operational gates (verdict/scope/stage) are reported separately from metadata confidence.",
        ],
    }
    if export_json:
        export_safe_json(export_json, payload, config.known_secrets())
        print(f"[✓] Exported resolution preview JSON to {export_json}")
    if export_csv and csv_rows:
        cols = [
            "file_id", "name", "field", "before_value", "before_confidence", "before_reason",
            "after_value", "after_confidence", "after_reason", "changed",
        ]
        export_safe_csv(export_csv, cols, csv_rows, config.known_secrets())
        print(f"[✓] Exported resolution preview CSV to {export_csv}")
    return payload


def run_resolver_parity(
    config: Config,
    db: Database,
    *,
    file_ids: Optional[List[str]] = None,
    export_json: Optional[Path] = None,
    export_csv: Optional[Path] = None,
    quiet: bool = False,
) -> Dict[str, Any]:
    """Prove preview/diagnose parity for the same snapshot, IDs and policy.

    Runs both read-only surfaces independently and compares every field (value, confidence, reason)
    plus the parent resolution and the accepted/rejected evidence fingerprint. Network requests,
    DB mutations and audio bytes are asserted to stay at zero. Operational gates are a separate
    dimension, never a difference in the metadata decision.
    """
    import hashlib

    from ..core import validation as validation_core

    preview = run_resolve_preview(
        config,
        db,
        file_ids=file_ids,
        export_json=None,
        export_csv=None,
        quiet=True,
    )
    diagnose = run_diagnose(
        config,
        db,
        file_ids=file_ids,
        export_json=None,
        export_csv=None,
        quiet=True,
    )
    if preview.get("mode") == "error" or diagnose.get("mode") == "error":
        return {
            "schema": "v2.1.4_resolver_parity",
            "mode": "error",
            "errors": (preview.get("errors") or []) + (diagnose.get("errors") or []),
            "network_requests": 0,
            "db_mutations": 0,
        }

    diag_by_id = {r["file_id"]: r for r in diagnose.get("records") or []}
    field_order = ("genre", "subgenre", "bpm", "key")
    comparisons: List[Dict[str, Any]] = []
    csv_rows: List[Dict[str, Any]] = []
    differences = 0
    for record in preview.get("records") or []:
        fid = record["file_id"]
        diag = diag_by_id.get(fid) or {}
        diag_norm = validation_core.normalized_decisions(diag.get("fields") or {})
        for name in field_order:
            pv = record.get("fields", {}).get(name) or {}
            dv = diag_norm.get(name) or {}
            matches = (
                (pv.get("after_value") or "") == (dv.get("value") or "")
                and (pv.get("after_confidence") or "") == (dv.get("confidence") or "")
                and (pv.get("after_reason") or "") == (dv.get("reason") or "")
            )
            if not matches:
                differences += 1
            row = {
                "file_id": short_file_id(fid, verbose=True),
                "field": name,
                "preview_value": pv.get("after_value") or "",
                "diagnose_value": dv.get("value") or "",
                "preview_confidence": pv.get("after_confidence") or "",
                "diagnose_confidence": dv.get("confidence") or "",
                "preview_reason": pv.get("after_reason") or "",
                "diagnose_reason": dv.get("reason") or "",
                "match": matches,
            }
            csv_rows.append(row)
            comparisons.append(row)

        preview_parent = (record.get("genre_resolution") or {}).get("genre") or ""
        diag_parent = (diag.get("genre_resolution") or {}).get("genre") or ""
        preview_used = hashlib.sha256(
            json.dumps(record.get("evidence_used") or [], sort_keys=True, default=str).encode()
        ).hexdigest()[:16]
        diag_used = hashlib.sha256(
            json.dumps(diag.get("evidence_used") or [], sort_keys=True, default=str).encode()
        ).hexdigest()[:16]
        preview_rejected = hashlib.sha256(
            json.dumps(record.get("evidence_rejected") or [], sort_keys=True, default=str).encode()
        ).hexdigest()[:16]
        diag_rejected = hashlib.sha256(
            json.dumps(diag.get("evidence_rejected") or [], sort_keys=True, default=str).encode()
        ).hexdigest()[:16]
        surface_parity = (
            preview_parent == diag_parent
            and preview_used == diag_used
            and preview_rejected == diag_rejected
        )
        if not surface_parity:
            differences += 1
        comparisons.append(
            {
                "file_id": short_file_id(fid, verbose=True),
                "field": "__surface__",
                "preview_parent": preview_parent,
                "diagnose_parent": diag_parent,
                "evidence_used_digest_equal": preview_used == diag_used,
                "evidence_rejected_digest_equal": preview_rejected == diag_rejected,
                "match": surface_parity,
            }
        )

    report: Dict[str, Any] = {
        "schema": "v2.1.4_resolver_parity",
        "mode": "read_only",
        "selection": {"file_ids": list(file_ids or []), "count": len(preview.get("records") or [])},
        "policy": preview.get("policy_after"),
        "fields_compared": len(preview.get("records") or []) * len(field_order),
        "differences": differences,
        "parity": differences == 0,
        "network_requests": 0,
        "db_mutations": 0,
        "audio_bytes_downloaded": 0,
        "comparisons": comparisons,
        "limitations": [
            "Parity compares two read-only surfaces over the same stored snapshot; it is not accuracy.",
            "Operational gates are excluded from the metadata-decision comparison by design.",
        ],
    }
    if not quiet:
        print("\n=== RESOLVER PARITY (preview vs diagnose; 0 network / 0 audio / 0 DB writes) ===")
        print(
            f"  Fields compared: {report['fields_compared']} across "
            f"{len(preview.get('records') or [])} ID(s)"
        )
        print(f"  Differences:     {differences}")
        print(f"  Parity:          {'PASS' if report['parity'] else 'FAIL'}\n")
        for row in comparisons:
            if not row.get("match"):
                print(f"  [✗] {row.get('file_id')} {row.get('field')}: {row}")
    if export_json:
        export_safe_json(export_json, report, config.known_secrets())
        print(f"[✓] Exported resolver parity JSON to {export_json}")
    if export_csv and csv_rows:
        cols = [
            "file_id", "field", "preview_value", "diagnose_value", "preview_confidence",
            "diagnose_confidence", "preview_reason", "diagnose_reason", "match",
        ]
        export_safe_csv(export_csv, cols, csv_rows, config.known_secrets())
        print(f"[✓] Exported resolver parity rows CSV to {export_csv}")
    return report

def run_review_export(
    config: Config,
    db: Database,
    *,
    scope: str = "library",
    file_ids: Optional[List[str]] = None,
    limit: int = 0,
    export_csv: Optional[Path] = None,
    export_json: Optional[Path] = None,
    quiet: bool = False,
) -> Dict[str, Any]:
    """Export blank-label review rows for human validation (read-only).

    The stable Drive file ID is the join key. Predictions, provenance and the source URL are
    reported; ``user_confirmed_*`` cells are left blank so the owner can fill them from their own
    listening. Nothing is written to Sheets or Drive.
    """
    from ..core import validation as validation_core
    from ..core.review import REVIEW_COLUMNS, build_review_rows, write_review_csv

    plan = validation_core.plan_validation(
        db, config, scope=scope, sample_limit=0, file_ids=file_ids or None
    )
    records = [r for r in plan["records"] if r.get("included")]
    if not records:
        print("[i] No included records matched; nothing exported.")
        return {"schema": "v2.1.4_review_export", "mode": "empty", "rows": 0, "db_mutations": 0}
    if limit and int(limit) > 0:
        records = records[: int(limit)]
    rows = build_review_rows(records)
    payload: Dict[str, Any] = {
        "schema": "v2.1.4_review_export",
        "mode": "read_only",
        "scope": scope,
        "rows": len(rows),
        "columns": REVIEW_COLUMNS,
        "network_requests": 0,
        "db_mutations": 0,
        "rows_data": rows,
        "limitations": [
            "Blank user_confirmed_* columns are intentional: labels must come from the owner.",
            "A prediction is not a verification and this export authorizes no write.",
        ],
    }
    if export_csv:
        write_review_csv(export_csv, rows)
        print(f"[✓] Exported {len(rows)} blank-label review row(s) to {export_csv}")
    if export_json:
        export_safe_json(export_json, payload, config.known_secrets())
        print(f"[✓] Exported review export JSON to {export_json}")
    if not quiet:
        print(f"  Rows: {len(rows)} (scope={scope}); fill user_confirmed_subgenre from your own judgement.")
    return payload


def run_review_score(
    config: Config,
    *,
    labels_path: Path,
    export_json: Optional[Path] = None,
    export_csv: Optional[Path] = None,
    quiet: bool = False,
) -> Dict[str, Any]:
    """Score a filled review CSV, stratifying exact-track provenance and parent-level agreement."""
    from ..core.review import read_review_rows, score_review_rows

    try:
        rows = read_review_rows(labels_path)
    except OSError as exc:
        print(f"[✗] Could not read --labels: {exc}")
        return {"schema": "v2.1.4_review_score", "mode": "error", "error": str(exc)}
    report = {
        "schema": "v2.1.4_review_score",
        "mode": "read_only",
        "labels_file": str(labels_path),
        "network_requests": 0,
        "db_mutations": 0,
        **score_review_rows(rows),
    }
    if not quiet:
        overall = report["overall"]
        print("\n=== LABELLED SUBGENRE REVIEW (offline scoring) ===")
        print(f"  Rows: {report['rows']} | labelled: {report['labelled_rows']} (coverage {report['coverage']:.0%})")
        print(
            "  Exact: "
            f"{overall['exact_correct']} correct / {overall['exact_errors']} error"
            f" / {overall['abstentions']} abstention"
        )
        print(
            "  Parent: "
            f"{overall['parent_correct']} correct / {overall['parent_errors']} error"
        )
        for name, bucket in report["by_stratum"].items():
            print(
                f"  [{name}] rows={bucket['rows']} labelled={bucket['labelled']} "
                f"exact={bucket['exact_correct']}/{bucket['exact_correct'] + bucket['exact_errors']} "
                f"parent={bucket['parent_correct']}/{bucket['parent_correct'] + bucket['parent_errors']}"
            )
        if report["duplicate_file_ids"]:
            print(f"  [!] Duplicate file IDs: {', '.join(report['duplicate_file_ids'][:5])}")
        print()
    if export_json:
        export_safe_json(export_json, report, config.known_secrets())
        print(f"[✓] Exported review score JSON to {export_json}")
    if export_csv:
        cols = [
            "stratum", "rows", "labelled", "coverage", "exact_correct", "exact_errors",
            "parent_correct", "parent_errors", "abstentions", "exact_accuracy", "parent_accuracy",
        ]
        strata_rows = [{"stratum": name, **bucket} for name, bucket in report["by_stratum"].items()]
        strata_rows.append({"stratum": "overall", **report["overall"]})
        export_safe_csv(export_csv, cols, strata_rows, config.known_secrets())
        print(f"[✓] Exported review score CSV to {export_csv}")
    return report


# ---------------------------------------------------------------------------
# v2.1.6 practical execution: shared routing diagnostics, parent-only routes,
# read-only source reconciliation and machine-owned Sheet suggestions.
# ---------------------------------------------------------------------------


def _load_exact_ids(file_ids: Optional[List[str]], ids_file: str = "") -> List[str]:
    """Exact-ID allowlist: repeatable --file-id plus one optional UTF-8 file. Never expands."""
    ids: List[str] = []
    for raw in file_ids or []:
        value = str(raw).strip()
        if value and value not in ids:
            ids.append(value)
    if str(ids_file or "").strip():
        path = Path(ids_file)
        if not path.is_file():
            raise RuntimeError(f"--ids-file not found: {ids_file}")
        for line in path.read_text(encoding="utf-8").splitlines():
            value = line.strip()
            if value and not value.startswith("#") and value not in ids:
                ids.append(value)
    return ids


def _mask_file_id(file_id: str) -> str:
    value = str(file_id or "")
    if len(value) <= 10:
        return value
    return f"{value[:6]}...{value[-4:]}"


def run_routing_explain(
    config: Config,
    db: Database,
    *,
    file_ids: Optional[List[str]] = None,
    ids_file: str = "",
    owner_taxonomy_policy: Optional[str] = None,
    export_json: Optional[Path] = None,
    verbose: bool = False,
    quiet: bool = False,
) -> Dict[str, Any]:
    """Read-only layered routing explanation for exact IDs. Zero network, zero writes."""
    from ..core.artist_rules import load_artist_rules as _load_rules
    from ..core.coverage import _disabled_families
    from ..core.manual_state import build_manual_snapshot, snapshot_record
    from ..core.owner_taxonomy import (
        normalize_owner_taxonomy_policy,
        owner_taxonomy_policy_from_config,
    )
    from ..core.routing import CONTRACT_VERSION, assess_route, explain_route
    from ..core.rules import hdrr_policy_from_config
    from ..core.validation import DEFAULT_MAX_ATTEMPTS, research_state

    wanted = _load_exact_ids(file_ids, ids_file)
    if not wanted:
        raise RuntimeError(
            "routing-explain requires at least one exact --file-id or --ids-file; scope never expands."
        )
    disabled = _disabled_families(config)
    artist_rules = _load_rules(db=db, config=config, active_only=True)
    hdrr_policy = hdrr_policy_from_config(config)
    eff_org_policy = (
        normalize_owner_taxonomy_policy(owner_taxonomy_policy)
        if owner_taxonomy_policy is not None
        else owner_taxonomy_policy_from_config(config)
    )
    # Offline surface: durable USER_LOCKED decisions are read, the Tracks sheet is not. The digest
    # therefore explains a route; it is explicitly not an approval digest.
    manual_snapshot = build_manual_snapshot(db, file_ids=wanted)
    records: List[Dict[str, Any]] = []
    unknown: List[str] = []
    for fid in wanted:
        track = db.get_track(fid)
        if track is None:
            unknown.append(fid)
            continue
        state, _reason = research_state(track, now_iso="", max_attempts=DEFAULT_MAX_ATTEMPTS)
        try:
            routing = assess_route(
                track,
                db.get_candidates(fid),
                disabled_families=disabled,
                artist_rules=artist_rules,
                hdrr_policy=hdrr_policy,
                manual_state=snapshot_record(manual_snapshot, fid),
                research_state=state,
                owner_taxonomy_policy=eff_org_policy,
            )
        except Exception as exc:  # a resolver failure must be reported, never hidden
            records.append(
                {"file_id": fid, "name": track.metadata.title, "error": config.redact(exc)}
            )
            continue
        records.append(routing)
        if not quiet:
            label = fid if verbose else _mask_file_id(fid)
            print(f"\n[{label}] {track.metadata.artist} - {track.metadata.title}")
            for line in explain_route(routing):
                print(f"  {line}")
            print(f"  decision digest: {routing['decision_digest']}")
    payload = {
        "mode": "read_only_routing_explain",
        "contract_version": CONTRACT_VERSION,
        "owner_taxonomy_policy": eff_org_policy,
        "network_requests": 0,
        "db_mutations": 0,
        "disabled_provider_families": sorted(disabled),
        "manual_snapshot": {
            "mode": manual_snapshot.get("mode"),
            "sheet_checked": bool(manual_snapshot.get("sheet_checked")),
            "digest": manual_snapshot.get("digest"),
        },
        "requested": len(wanted),
        "records": records,
        "unknown_ids": unknown,
        "notes": [
            "The manual layer reads durable USER_LOCKED decisions only; the Tracks sheet is not read here, so this digest is explanatory and never an approval digest.",
            "Destination and execution layers are 'not_checked' offline: run parent-route-plan for a live folder check.",
            "A blank parent with excluded candidates is attributed to a provider/version exclusion, not guessed.",
            "This command never writes, moves, contacts a provider or authorises a move.",
        ],
    }
    if not quiet:
        print(
            f"\n=== ROUTING EXPLAIN ({CONTRACT_VERSION}) ===\n"
            f"  Requested: {len(wanted)} | explained: {len(records)} | unknown IDs: {len(unknown)}\n"
        )
    if export_json:
        export_safe_json(export_json, payload, config.known_secrets())
        print(f"[✓] Exported routing explanation to {export_json}")
    return payload


def run_route_compare(
    *,
    validation_path: Path,
    plan_path: Path,
    export_json: Optional[Path] = None,
    sample_limit: int = 25,
) -> Dict[str, Any]:
    """Offline exact-ID comparison of a validation export and a move-plan export."""
    from ..core.route_compare import compare_exports, summarize

    for label, path in (("validation", validation_path), ("plan", plan_path)):
        if path is None or not Path(path).is_file():
            raise RuntimeError(f"--{label} must be an existing JSON export file.")
    validation = json.loads(Path(validation_path).read_text(encoding="utf-8"))
    plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    report = compare_exports(validation, plan, sample_limit=sample_limit)
    print("\n=== VALIDATION vs MOVE-PLAN (exact IDs, offline) ===")
    for line in summarize(report):
        print(f"  {line}")
    print("  [!] Samples keep real Drive IDs; publish counts only.")
    if export_json:
        export_safe_json(export_json, report, set())
        print(f"[✓] Exported comparison JSON to {export_json}")
    return report


def run_parent_route_plan(
    config: Config,
    db: Database,
    *,
    file_ids: Optional[List[str]] = None,
    ids_file: str = "",
    export_json: Optional[Path] = None,
    max_items: int = 2,
    allowlist_folder_ids: Optional[List[str]] = None,
    verbose: bool = False,
    drive_override: Optional[Any] = None,
    sheets_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """Build the read-only, per-ID, digest-bound parent-only route plan."""
    from ..core.drive_moves import MAX_PARENT_ROUTE_ITEMS, build_parent_route_plan
    from ..core.manual_state import build_manual_snapshot

    wanted = _load_exact_ids(file_ids, ids_file)
    if not wanted:
        raise RuntimeError(
            "parent-route-plan requires explicit exact --file-id values; it never expands scope."
        )
    if max_items > MAX_PARENT_ROUTE_ITEMS:
        raise RuntimeError(
            f"The initial parent-only pilot is capped at {MAX_PARENT_ROUTE_ITEMS} exact IDs."
        )
    drive = _resolve_drive_service(config, drive_override)
    if drive is None:
        print("[✗] Google authentication is required to build a parent-route plan.")
        return {"mode": "error", "error": "authentication_required"}

    # Manual authority is read through the supported read-only Sheets service. If it cannot be
    # read, the plan holds every requested ID: an unavailable Sheet is never "unlocked".
    sheets = sheets_override
    if sheets is None:
        from ..services.sheets import SheetsService

        creds = GoogleAuthManager(config).get_credentials()
        if not creds:
            raise RuntimeError(
                "Google authentication is required to read the Tracks sheet for parent-route-plan; "
                "manual authority is never assumed from an unread Sheet."
            )
        sheets = SheetsService(creds)
    manual_snapshot = build_manual_snapshot(
        db, sheets=sheets, spreadsheet_id=config.sheet_id, file_ids=wanted
    )

    plan = build_parent_route_plan(
        db,
        config,
        drive,
        source_folder_id=config.source_folder_id,
        vault_folder_id=config.vault_folder_id,
        file_ids=wanted,
        allowlist_folder_ids=allowlist_folder_ids or None,
        manual_snapshot=manual_snapshot,
        max_items=max_items,
    )
    counts = plan.get("counts") or {}
    print("\n=== PARENT-ONLY ROUTE PLAN (read-only, opt-in) ===")
    print(f"  Plan SHA-256:               {plan['plan_sha256']}")
    print(
        f"  Manual authority:           {manual_snapshot.get('sheet_status')} "
        f"(sheet_read={manual_snapshot.get('sheet_checked')}, digest={manual_snapshot.get('digest', '')[:12]})"
    )
    print(f"  Requested / executable:     {counts.get('requested', 0)} / {counts.get('items', 0)} (cap {plan.get('max_items')})")
    print(f"  Already correct:            {counts.get('already_correct', 0)}")
    print(f"  Holds:                      {counts.get('holds', 0)} {counts.get('holds_by_reason', {})}")
    print(f"  Explicit-review items:      {counts.get('explicit_review_required', 0)} (single-source MEDIUM)")
    for item in plan.get("items") or []:
        label = item["file_id"] if verbose else _mask_file_id(item["file_id"])
        print(
            f"  [>] {label} {item['name']} -> {item['parent_genre']} "
            f"({item['destination_parent_id']}, subgenre={item['subgenre']})"
        )
        print(f"      decision digest: {item['decision_digest']} review_required={item['explicit_review_required']}")
        manual = item.get("manual") or {}
        print(
            f"      manual: row={manual.get('sheet_row') or '-'} sheet={manual.get('user_genre') or '-'}"
            f"/{manual.get('user_subgenre') or '-'} locked={manual.get('locked_genre') or '-'}"
            f"/{manual.get('locked_subgenre') or '-'}"
        )
    for hold in plan.get("holds") or []:
        print(f"  [!] {_mask_file_id(hold['file_id'])} {hold['reason']}: {hold.get('detail', '')}")
    print("  [!] move_authorized=False, executable=False: this plan is not an authorization.")
    print("  [!] Execution needs the exact digest PLUS an explicit --approve-file-id for every item.")
    if export_json:
        export_safe_json(export_json, plan, config.known_secrets())
        print(f"[✓] Saved parent-route plan to {export_json}")
    else:
        print("  [!] No --export-json given: this plan cannot be executed later.")
    return plan


def run_parent_route_execute(
    config: Config,
    db: Database,
    *,
    plan_path: Optional[Path],
    confirm_sha256: str,
    approve_file_ids: Optional[List[str]] = None,
    max_items: int = 2,
    journal_path: Optional[Path] = None,
    drive_override: Optional[Any] = None,
    sheets_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """Execute exactly one approved parent-only plan; no retry of an unknown outcome."""
    from ..core.drive_moves import execute_parent_route_plan
    from ..core.manual_state import build_manual_snapshot

    if plan_path is None or not Path(plan_path).is_file():
        raise RuntimeError("parent-route-execute requires an existing --plan JSON file.")
    if not str(confirm_sha256 or "").strip():
        raise RuntimeError("parent-route-execute requires --confirm-sha256 matching the plan digest.")
    if not (approve_file_ids or []):
        raise RuntimeError("parent-route-execute requires --approve-file-id for every planned item.")
    if journal_path is None:
        raise RuntimeError("parent-route-execute requires --journal (durable intent before the move).")
    plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    drive = _resolve_drive_service(config, drive_override)
    if drive is None:
        print("[✗] Google authentication is required to execute a parent route.")
        return {"mode": "error", "error": "authentication_required"}
    sheets = sheets_override
    if sheets is None:
        from ..services.sheets import SheetsService

        creds = GoogleAuthManager(config).get_credentials()
        if not creds:
            raise RuntimeError(
                "Google authentication is required to re-read the Tracks sheet before executing a "
                "parent route; manual authority is never assumed from an unread Sheet."
            )
        sheets = SheetsService(creds)
    item_ids = [str(i.get("file_id")) for i in (plan.get("items") or [])]
    manual_snapshot = build_manual_snapshot(
        db, sheets=sheets, spreadsheet_id=config.sheet_id, file_ids=item_ids
    )
    result = execute_parent_route_plan(
        config,
        db,
        drive,
        plan,
        str(confirm_sha256).strip(),
        approve_file_ids=list(approve_file_ids or []),
        max_items=max_items,
        journal_path=journal_path,
        sheets=sheets,
        manual_snapshot=manual_snapshot,
    )
    counts = result.get("counts") or {}
    print("\n=== PARENT-ONLY ROUTE EXECUTION ===")
    print(f"  Journal manifest:           {result.get('manifest_id')}")
    print(f"  Status:                     {result.get('status')}")
    print(f"  Moved / already correct:    {counts.get('moved', 0)} / {counts.get('already_correct', 0)}")
    print(f"  Stale / recheck-held:       {counts.get('stale_plan', 0)} / {counts.get('held_recheck', 0)}")
    print(f"  Conflicts / failed:         {counts.get('conflict', 0)} / {counts.get('failed', 0)}")
    print(f"  Unknown (reconcile):        {counts.get('unknown_needs_reconcile', 0)}")
    print(f"  Manual sheet read:          {manual_snapshot.get('sheet_status')} ({manual_snapshot.get('mode')})")
    if counts.get("unknown_needs_reconcile"):
        print("  [!] An unknown outcome is never retried automatically. Reconcile from the journal first.")
    return result


@progress_operation("Inventory reconciliation", operation_name="reconcile")
def run_inventory_reconcile(
    config: Config,
    db: Database,
    *,
    sample_limit: int = 50,
    export_json: Optional[Path] = None,
    drive_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """Read-only classification of stored source IDs against live Drive listings."""
    from ..core.inventory_reconcile import classify_source_membership

    drive = _resolve_drive_service(config, drive_override)
    if drive is None:
        print("[✗] Google authentication is required for source reconciliation.")
        return {"mode": "error", "error": "authentication_required"}
    report = classify_source_membership(db, config, drive, sample_limit=sample_limit)
    counts = report.get("counts") or {}
    print("\n=== SOURCE MEMBERSHIP RECONCILIATION (read-only) ===")
    print(f"  Inventory source tracks:    {counts.get('inventory_source_tracks', 0)}")
    print(f"  Direct listing audio:       {counts.get('direct_listing_audio_items', 0)}")
    print(f"  Recursive listing audio:    {counts.get('recursive_listing_audio_items', 0)}")
    print(f"  Matched direct:             {counts.get('matched_direct', 0)}")
    print(f"  Recursive-only:             {counts.get('matched_recursive_only', 0)}")
    print(f"  Not listed (total/sampled): {counts.get('inventory_not_listed_total', 0)} / {counts.get('sampled_not_listed', 0)}")
    print(f"  Listed not inventoried:     {counts.get('listed_not_in_inventory_total', 0)}")
    print(f"  Classifications:            {counts.get('classifications', {})}")
    print("  [!] A listing gap is evidence, never proof of deletion. No inventory mutation was performed.")
    if export_json:
        export_safe_json(export_json, report, config.known_secrets())
        print(f"[✓] Exported reconciliation JSON to {export_json}")
    return report


def run_suggestion_sync(
    config: Config,
    db: Database,
    *,
    apply: bool = False,
    approval_hash: str = "",
    journal_path: Optional[Path] = None,
    export_json: Optional[Path] = None,
    max_rows: int = 25,
    file_ids: Optional[List[str]] = None,
    sheets_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """Preview (default) or apply the machine-owned Suggested/State columns."""
    from ..core.suggestion_sync import apply_suggestions, plan_suggestions

    sheets = sheets_override
    if sheets is None:
        creds = GoogleAuthManager(config).get_credentials()
        if not creds:
            raise RuntimeError("Google authentication is required for suggestion-sync.")
        sheets = SheetsService(creds)
    preview = plan_suggestions(
        db, config, sheets, max_rows=max_rows, file_ids=_load_exact_ids(file_ids) or None
    )
    counts = preview.get("counts") or {}
    print("\n=== SUGGESTION SYNC (machine-owned columns) ===")
    print(f"  Preview hash:               {preview.get('preview_hash')}")
    print(f"  Rows considered / updates:  {counts.get('rows_considered', 0)} / {counts.get('planned_updates', 0)}")
    print(f"  No change:                  {counts.get('no_change', 0)}")
    print(f"  Holds:                      {counts.get('holds', 0)} {counts.get('holds_by_reason', {})}")
    print("  [!] Only Suggested*/State columns are written; User Genre/User Subgenre and legacy fields are untouched.")
    payload: Dict[str, Any] = preview
    if apply:
        if journal_path is None:
            raise RuntimeError("--apply requires --journal.")
        result = apply_suggestions(
            config,
            db,
            sheets,
            preview,
            str(approval_hash or ""),
            str(journal_path),
            max_row_updates=max_rows,
        )
        payload = {"preview": preview, "apply": result}
        print(f"  Apply status:               {result.get('status')}")
        if result.get("refused"):
            print(f"  [✗] Refused: {result.get('refused')} - {result.get('detail', '')}")
        if result.get("observed"):
            print(f"  Observed:                   {result.get('observed')}")
    elif not export_json:
        print("  [!] Preview only. Save it with --export-json before requesting approval.")
    if export_json:
        export_safe_json(export_json, payload, config.known_secrets())
        print(f"[✓] Exported suggestion report to {export_json}")
    return payload


# ---------------------------------------------------------------------------
# v2.1.7: full-library audit, missing Sheet rows, bounded bulk parent routing
# ---------------------------------------------------------------------------


def _resolve_sheets_service(config: Config, override: Optional[Any] = None) -> Optional[Any]:
    """Read-only Sheets service, or ``None`` when Google authentication is unavailable."""
    if override is not None:
        return override
    creds = GoogleAuthManager(config).get_credentials()
    if not creds:
        return None
    return SheetsService(creds)


def _resolve_controlled_sheets_service(config: Config) -> Optional[Any]:
    """Write-capable Sheets service for a separately approved apply, or ``None`` without auth.

    Previews never resolve this: only an ``--apply`` path that already carries the exact preview
    digest, a journal and per-ID approvals asks for the controlled service, and the executor still
    refuses any service without ``write_values_raw``.
    """
    creds = GoogleAuthManager(config).get_credentials()
    if not creds:
        return None
    return ControlledSheetsService(creds)


def _collect_vault_folder_map(
    drive: Any, vault_root: str, *, limit: int = 40
) -> Dict[str, Any]:
    """Bounded, read-only Vault folder map for placement checks.

    Returns ``{"folders": {name: [ids]}, "subfolders": {name: [ids]}, "parents": {child: parent}}``
    describing the Vault root's direct folders and, for at most ``limit`` of them, their direct
    subfolders. Second-level *names* are exposed so an existing genre folder that lives one level
    deeper still resolves (instead of being reported as a missing destination); subgenre folders
    never match a parent-genre key because the shared routing contract normalises both sides. It
    creates, renames and moves nothing, and deeper nesting stays ``unknown`` rather than guessed.
    """
    folders = drive.get_children_folders(vault_root) or {}
    parents: Dict[str, str] = {}
    subfolders: Dict[str, List[str]] = {}
    nested: Dict[str, Dict[str, List[str]]] = {}
    checked = 0
    for _name, ids in folders.items():
        for folder_id in list(ids)[:limit]:
            if checked >= limit:
                break
            checked += 1
            try:
                children = drive.get_children_folders(str(folder_id)) or {}
            except Exception:
                continue
            for child_name, child_ids in children.items():
                bucket = subfolders.setdefault(str(child_name), [])
                child_list = [str(i) for i in list(child_ids)[:limit] if str(i)]
                if child_list:
                    nested.setdefault(str(folder_id), {})[str(child_name)] = child_list
                for child_id in child_list:
                    parents[str(child_id)] = str(folder_id)
                    if str(child_id) not in bucket:
                        bucket.append(str(child_id))
        if checked >= limit:
            break
    return {
        "folders": {str(k): [str(i) for i in v] for k, v in folders.items()},
        "subfolders": subfolders,
        "parents": parents,
        "nested": nested,
    }


@progress_operation("Library audit", operation_name="audit")
def run_library_audit(
    config: Config,
    db: Database,
    *,
    scope: str = "all",
    file_ids: Optional[List[str]] = None,
    ids_file: str = "",
    export_json: Optional[Path] = None,
    export_csv: Optional[Path] = None,
    sample_limit: int = 10,
    include_vault_map: bool = True,
    drive_override: Optional[Any] = None,
    folder_limit: int = 40,
    export_summary: Optional[Path] = None,
) -> Dict[str, Any]:
    """Read-only full-library audit across source and Vault (zero writes, zero provider calls)."""
    from ..core.library_audit import audit_summary_lines, build_library_audit, write_audit_exports

    wanted = _load_exact_ids(file_ids, ids_file)
    vault_folders: Optional[Dict[str, Any]] = None
    vault_parents: Dict[str, str] = {}
    vault_nested: Dict[str, Dict[str, List[str]]] = {}
    vault_map_note = "no Drive service; Vault placement reported as unknown"
    if include_vault_map:
        drive = _resolve_drive_service(config, drive_override)
        if drive is not None:
            try:
                folder_map = _collect_vault_folder_map(
                    drive, config.vault_folder_id, limit=max(1, int(folder_limit))
                )
                merged: Dict[str, List[str]] = {}
                for source_map in (folder_map["folders"], folder_map.get("subfolders") or {}):
                    for name, ids in source_map.items():
                        bucket = merged.setdefault(str(name), [])
                        for folder_id in ids:
                            if str(folder_id) not in bucket:
                                bucket.append(str(folder_id))
                vault_folders = merged or None
                vault_parents = folder_map["parents"]
                vault_nested = folder_map.get("nested") or {}
                vault_map_note = (
                    f"Vault folders read: {sum(len(v) for v in (folder_map['folders'] or {}).values())}, "
                    f"subfolders mapped: {len(vault_parents)}"
                )
            except Exception as exc:
                vault_map_note = f"Vault folder read failed: {config.redact(exc)}"

    report = build_library_audit(
        db,
        config,
        scope=scope,
        file_ids=wanted or None,
        vault_folders=vault_folders,
        vault_folder_parents=vault_parents,
        nested_folders=vault_nested,
        sample_limit=sample_limit,
    )
    print("\n=== FULL-LIBRARY AUDIT (READ-ONLY) ===")
    for line in audit_summary_lines(report):
        print(line)
    print(f"  Vault folder map: {vault_map_note}")
    if export_json or export_csv or export_summary:
        written = write_audit_exports(
            report, json_path=export_json, csv_path=export_csv, summary_path=export_summary
        )
        if written["json"]:
            print(f"[✓] Exported audit JSON to {written['json']} ({written['records']} records)")
        if written["csv"]:
            print(f"[✓] Exported audit CSV to {written['csv']}")
        if written["summary"]:
            print(f"[✓] Exported compact audit summary to {written['summary']} (no per-record rows)")
    else:
        print("  [!] Preview only. Save it with --export-json / --export-csv / --export-summary.")
    return report


def run_sheet_row_repair(
    config: Config,
    db: Database,
    *,
    scope: str = "all",
    file_ids: Optional[List[str]] = None,
    ids_file: str = "",
    apply: bool = False,
    approval_hash: str = "",
    approve_file_ids: Optional[List[str]] = None,
    journal_path: Optional[Path] = None,
    export_json: Optional[Path] = None,
    max_items: Optional[int] = None,
    sheets_override: Optional[Any] = None,
    controlled_sheets_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """Preview (default) or separately approved append of genuinely missing Tracks rows."""
    from ..core.sheet_row_recovery import (
        build_row_recovery_plan,
        execute_row_recovery_plan,
    )

    sheets = _resolve_sheets_service(config, sheets_override)
    if sheets is None:
        raise RuntimeError(
            "Google authentication is required to read the Tracks sheet; missing rows are never "
            "inferred from an unread Sheet."
        )
    wanted = _load_exact_ids(file_ids, ids_file)
    plan = build_row_recovery_plan(
        config,
        db,
        sheets,
        scope=scope,
        file_ids=wanted or None,
        max_items=max_items,
    )
    counts = plan.get("counts") or {}
    from ..services.sheets import _col_letter

    print("\n=== MISSING SHEET ROW RECOVERY (READ-ONLY PREVIEW) ===")
    print(f"  Scope:                      {scope}")
    print(f"  Status:                     {plan.get('status')}")
    if plan.get("refused_reason"):
        print(f"  Refused reason:             {plan.get('refused_reason')}")
        print(f"  Refused detail:             {plan.get('refused_detail')}")
    identity = plan.get("identity_columns") or {}
    positions = identity.get("positions") or {}
    if positions:
        labels = identity.get("labels") or {}
        print(
            "  Row payload columns:        "
            + ", ".join(
                f"{role}={_col_letter(int(position) + 1)}"
                + (f" ({labels[role]})" if labels.get(role) else "")
                for role, position in positions.items()
            )
            + f" [layout={identity.get('layout') or 'unresolved'}]"
        )
    if identity.get("missing"):
        print(f"  Missing payload headers:    {', '.join(identity.get('missing') or [])}")
    print(f"  Plan digest:                {plan.get('plan_sha256')}")
    print(f"  Missing rows proposed:      {counts.get('items', len(plan.get('items') or []))}")
    print(f"  Holds:                      {counts.get('holds', len(plan.get('holds') or []))}")
    if plan.get("target_range"):
        print(f"  Target range:               {plan.get('target_range')}")
    for hold in (plan.get("holds") or [])[:5]:
        print(f"    held {hold.get('file_id')}: {hold.get('reason')}")
    payload: Dict[str, Any] = plan
    if apply:
        if journal_path is None:
            raise RuntimeError("--apply requires --journal (durable intent before the append).")
        if not str(approval_hash or "").strip():
            raise RuntimeError("--apply requires --approval-hash from this exact preview.")
        if bool(getattr(config, "dry_run", True)):
            raise RuntimeError(
                "Refusing row recovery: DRY_RUN is enabled; a live append needs DRY_RUN=false."
            )
        # The preview service is read-only by design. The approved append needs the controlled
        # writer, resolved here (never earlier) so no preview path can reach a write-capable client.
        write_sheets = controlled_sheets_override
        if write_sheets is None and sheets_override is not None and hasattr(
            sheets_override, "write_values_raw"
        ):
            write_sheets = sheets_override
        if write_sheets is None:
            write_sheets = _resolve_controlled_sheets_service(config)
        if write_sheets is None:
            raise RuntimeError(
                "Google authentication is required to append Tracks rows; an approved append is "
                "never attempted without the controlled Sheets service."
            )
        result = execute_row_recovery_plan(
            config,
            db,
            write_sheets,
            plan,
            str(approval_hash).strip(),
            approve_file_ids=list(approve_file_ids or []),
            journal_path=str(journal_path),
        )
        payload = {"preview": plan, "apply": result}
        print("\n=== MISSING SHEET ROW RECOVERY (APPLY) ===")
        print(f"  Status:                     {result.get('status')}")
        print(f"  Journal manifest:           {result.get('manifest_id')}")
        print(f"  Rows appended:              {(result.get('counts') or {}).get('appended', 0)}")
        transport = (result.get("verification") or {}).get("write_transport")
        if transport == "single_attempt":
            print("  Write transport:            single_attempt (no client retries)")
        elif transport:
            print(f"  Write transport:            {transport} (client retries allowed)")
        if result.get("status") in ("stale_plan", "held_recheck"):
            print("  [!] Nothing was appended: re-preview and re-approve.")
        if result.get("status") == "unknown_needs_reconcile":
            print("  [!] Unknown write outcome: reconcile the IDs before any retry.")
    else:
        print("  [!] Preview only. Save it with --export-json before requesting approval.")
    if export_json:
        export_safe_json(export_json, payload, config.known_secrets())
        print(f"[✓] Exported row-recovery report to {export_json}")
    return payload


def run_parent_route_batch_plan(
    config: Config,
    db: Database,
    *,
    scope: str = "all",
    file_ids: Optional[List[str]] = None,
    ids_file: str = "",
    max_items: int = 10,
    allowlist_folder_ids: Optional[List[str]] = None,
    mapping_path: Optional[str] = None,
    owner_taxonomy_policy: Optional[str] = None,
    enforce_licensing: bool = False,
    export_json: Optional[Path] = None,
    verbose: bool = False,
    show_progress: bool = True,
    drive_override: Optional[Any] = None,
    sheets_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """Build the read-only bounded bulk parent-route plan (source and existing Vault)."""
    from ..core.manual_state import build_manual_snapshot
    from ..core.parent_route_batch import (
        BATCH_HARD_CAP_ITEMS,
        build_parent_route_batch_plan,
    )
    from .v223 import _planner_progress_printer

    if not (1 <= int(max_items) <= BATCH_HARD_CAP_ITEMS):
        raise RuntimeError(f"--max-items must be between 1 and {BATCH_HARD_CAP_ITEMS}.")
    drive = _resolve_drive_service(config, drive_override)
    if drive is None:
        print("[✗] Google authentication is required to build a bulk parent-route plan.")
        return {"mode": "error", "error": "authentication_required"}
    sheets = _resolve_sheets_service(config, sheets_override)
    if sheets is None:
        raise RuntimeError(
            "Google authentication is required to read the Tracks sheet; manual authority is never "
            "assumed from an unread Sheet."
        )
    wanted = _load_exact_ids(file_ids, ids_file)
    manual_snapshot = None
    if wanted:
        manual_snapshot = build_manual_snapshot(
            db, sheets=sheets, spreadsheet_id=config.sheet_id, file_ids=wanted
        )
    else:
        # Scope discovery still needs manual authority for every candidate the planner considers.
        manual_snapshot = build_manual_snapshot(db, sheets=sheets, spreadsheet_id=config.sheet_id)
    folder_mapping = {}
    if mapping_path:
        folder_mapping = json.loads(Path(mapping_path).read_text(encoding="utf-8"))
    plan = build_parent_route_batch_plan(
        config,
        db,
        drive,
        scope=scope,
        file_ids=wanted or None,
        max_items=int(max_items),
        manual_snapshot=manual_snapshot,
        allowlist_folder_ids=allowlist_folder_ids or None,
        folder_mapping=folder_mapping,
        owner_taxonomy_policy=owner_taxonomy_policy,
        enforce_licensing=bool(enforce_licensing),
        progress_callback=_planner_progress_printer(show_progress),
    )
    counts = plan.get("counts") or {}
    org_policy = str(plan.get("owner_taxonomy_policy") or "default")
    org_version = str(plan.get("owner_taxonomy_policy_version") or "")
    print("\n=== BULK PARENT ROUTE PLAN (READ-ONLY) ===")
    print(f"  Scope:                      {plan.get('scope', scope)}")
    print(f"  Owner taxonomy policy:      {org_policy}" + (f" ({org_version})" if org_version else ""))
    print(f"  Licensing enforcement:      {'on' if plan.get('enforce_licensing') else 'off (disclosed)'}")
    print(f"  Items / already correct:    {counts.get('items', 0)} / {counts.get('already_correct', 0)}")
    print(f"  Owner taxonomy overrides:   {counts.get('owner_taxonomy_overrides', 0)}")
    print(f"  Holds / deferred:           {counts.get('holds', 0)} / {counts.get('deferred', 0)}")
    print(f"  Batch cap:                  {plan.get('max_items')} (hard cap 25)")
    print(f"  Plan digest:                {plan.get('plan_sha256')}")
    for item in (plan.get("items") or [])[:10]:
        fid = item.get("file_id") if verbose else _mask_file_id(item.get("file_id"))
        dest_disp = item.get("destination_path") or item.get("destination_name") or item.get("destination_parent_id")
        print(
            f"    {item.get('route_kind')}: {fid} [{item.get('parent_genre')}] -> {dest_disp}"
        )
    for hold in (plan.get("holds") or [])[:5]:
        print(f"    held {hold.get('file_id')}: {hold.get('reason')}")
    print("  [!] Preview only: nothing is moved. Approve the exact digest and IDs separately.")
    if export_json:
        export_safe_json(export_json, plan, config.known_secrets())
        print(f"[✓] Exported bulk plan to {export_json}")
    return plan


def run_parent_route_batch_execute(
    config: Config,
    db: Database,
    *,
    plan_path: Optional[Path],
    confirm_sha256: str,
    approve_file_ids: Optional[List[str]] = None,
    journal_path: Optional[Path] = None,
    drive_override: Optional[Any] = None,
    sheets_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """Execute exactly one approved bulk plan; one attempt per file, unknown never retried."""
    from ..core.manual_state import build_manual_snapshot
    from ..core.parent_route_batch import execute_parent_route_batch_plan
    from ..db_lock import ensure_database_lock

    if plan_path is None or not Path(plan_path).is_file():
        raise RuntimeError("parent-route-batch-execute requires an existing --plan JSON file.")
    if not str(confirm_sha256 or "").strip():
        raise RuntimeError("parent-route-batch-execute requires --confirm-sha256 of the approved plan.")
    if not (approve_file_ids or []):
        raise RuntimeError("parent-route-batch-execute requires --approve-file-id for every item.")
    if journal_path is None:
        raise RuntimeError("parent-route-batch-execute requires --journal.")
    plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    drive = _resolve_drive_service(config, drive_override)
    if drive is None:
        print("[✗] Google authentication is required to execute a bulk parent route.")
        return {"mode": "error", "error": "authentication_required"}
    sheets = _resolve_sheets_service(config, sheets_override)
    if sheets is None:
        raise RuntimeError(
            "Google authentication is required to re-read the Tracks sheet before executing."
        )
    item_ids = [str(i.get("file_id")) for i in (plan.get("items") or [])]
    with ensure_database_lock(config.db_path):
        manual_snapshot = build_manual_snapshot(
            db, sheets=sheets, spreadsheet_id=config.sheet_id, file_ids=item_ids
        )
        result = execute_parent_route_batch_plan(
            config,
            db,
            drive,
            plan,
            str(confirm_sha256).strip(),
            approve_file_ids=list(approve_file_ids or []),
            journal_path=journal_path,
            sheets=sheets,
            manual_snapshot=manual_snapshot,
        )
    counts = result.get("counts") or {}
    inv = result.get("invocation_counts") or {}
    print("\n=== BULK PARENT ROUTE EXECUTION ===")
    print(f"  Journal manifest:           {result.get('manifest_id')}")
    print(f"  Status:                     {result.get('status')}")
    if inv:
        print(
            f"  This invocation:            moved={inv.get('moved_this_run', 0)}, "
            f"attempted={inv.get('attempted_this_run', 0)}, "
            f"skipped_already_moved={inv.get('skipped_already_moved', 0)}, "
            f"already_correct={inv.get('already_correct_this_run', 0)}"
        )
    print(f"  Historical/cumulative moved / already correct: {counts.get('moved', 0)} / {counts.get('already_correct', 0)}")
    print(f"  Stale / recheck-held:       {counts.get('stale_plan', 0)} / {counts.get('held_recheck', 0)}")
    print(f"  Conflicts / failed:         {counts.get('conflict', 0)} / {counts.get('failed', 0)}")
    print(f"  Needs local repair:         {counts.get('needs_local_repair', 0)}")
    print(f"  Unknown (reconcile):        {counts.get('unknown_needs_reconcile', 0)}")
    if counts.get("unknown_needs_reconcile"):
        print("  [!] An unknown outcome is never retried automatically. Reconcile from the journal first.")
    return result


def run_parent_route_batch_rollback(
    config: Config,
    db: Database,
    *,
    manifest_id: str,
    export_json: Optional[Path] = None,
    confirm_sha256: str = "",
    journal_path: Optional[Path] = None,
    drive_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """Preview (default) or execute the exact journal-bound rollback of a bulk batch."""
    from ..core.parent_route_batch import build_batch_rollback_plan, execute_batch_rollback_plan

    plan = build_batch_rollback_plan(db, str(manifest_id or "").strip())
    print("\n=== BULK PARENT ROUTE ROLLBACK (READ-ONLY PREVIEW) ===")
    print(f"  Journal manifest:           {plan.get('manifest_id')}")
    print(f"  Items:                      {len(plan.get('items') or [])}")
    print(f"  Rollback digest:            {plan.get('plan_sha256')}")
    for item in (plan.get("items") or [])[:10]:
        print(
            f"    {_mask_file_id(item.get('file_id'))}: restore to {item.get('original_parent_id')} "
            f"({item.get('restore_kind')})"
        )
    payload: Dict[str, Any] = plan
    if str(confirm_sha256 or "").strip():
        from ..db_lock import ensure_database_lock

        drive = _resolve_drive_service(config, drive_override)
        if drive is None:
            raise RuntimeError("Google authentication is required to execute a rollback.")
        with ensure_database_lock(config.db_path):
            result = execute_batch_rollback_plan(
                config,
                db,
                drive,
                plan,
                str(confirm_sha256).strip(),
                journal_path=journal_path,
            )
        payload = {"plan": plan, "apply": result}
        print("\n=== BULK PARENT ROUTE ROLLBACK (APPLY) ===")
        print(f"  Status:                     {result.get('status')}")
        print(f"  Restored / unknown:         {(result.get('counts') or {}).get('restored', 0)} / "
              f"{(result.get('counts') or {}).get('unknown_needs_reconcile', 0)}")
    else:
        print("  [!] Preview only. Pass --confirm-sha256 to execute exactly this digest.")
    if export_json:
        export_safe_json(export_json, payload, config.known_secrets())
        print(f"[✓] Exported rollback report to {export_json}")
    return payload


# --------------------------------------------------------------------------------------------
# v2.2.0 — provider registry, reliability, key recovery, key sync and Vault folder creation
# --------------------------------------------------------------------------------------------


def run_providers(config: Config, export_json: Optional[Path] = None) -> Dict[str, Any]:
    """Print the provider capability/licensing registry and what is configured now (0 network)."""
    from ..core.provider_registry import registry_report

    report = registry_report(config)
    print("\n=== PROVIDER REGISTRY (v2.2.0) ===")
    print(f"  {'Provider':22} {'Fields':34} {'Hard dance':11} {'Persistence':20} Verdict")
    for row in report["providers"]:
        print(
            f"  {row['label'][:22]:22} {','.join(row['fields'])[:34]:34} "
            f"{row['coverage_hard_dance']:11} {row['persistence'][:20]:20} {row['verdict']}"
        )
    print("  Key-capable order: " + ", ".join(report["key_providers"]))
    for attribution in report["attributions"]:
        print(f"  [i] Attribution required: {attribution}")
    print("  [i] Beatport requires a written partner agreement; TuneBat has no public API.")
    if export_json:
        export_safe_json(export_json, report, config.known_secrets())
        print(f"[✓] Exported provider registry to {export_json}")
    return report


def run_reliability(
    config: Config,
    db: Database,
    *,
    scope: str = "all",
    export_json: Optional[Path] = None,
    reconcile_run_ids: Optional[List[int]] = None,
    journal: Optional[Path] = None,
    job_reader: Optional[Any] = None,
) -> Dict[str, Any]:
    """Diagnose hydration stalls, phantom runs and honest progress; optionally abandon dead runs."""
    from ..core.reliability import diagnose_engine_reliability, reconcile_phantom_runs

    diagnostic = diagnose_engine_reliability(db, job_reader=job_reader)
    hydration = diagnostic["hydration"]
    print("\n=== ENGINE RELIABILITY (READ-ONLY) ===")
    table = diagnostic["process_table"]
    print(f"  Process table:              {'readable' if table['available'] else 'UNKNOWN'}")
    print(f"  Live engine jobs:           {len(table['engine_jobs'])}")
    print(f"  Persisted runs:             {len(diagnostic['runs'])}")
    print(f"  Phantom (dead but running):  {len(diagnostic['phantom_runs'])}")
    print(f"  Hydration pending:          {hydration['pending_total']}")
    print(f"  Hydration stalled:          {hydration['stalled_total']}")
    for code, count in sorted(hydration["by_code"].items()):
        print(f"    {code:32} {count}")
    if diagnostic["phantom_runs"]:
        print("  [i] Phantom runs are never killed or rewritten without --reconcile-run-id + --journal.")
    result: Dict[str, Any] = {"diagnostic": diagnostic, "reconcile": None}
    if reconcile_run_ids:
        result["reconcile"] = reconcile_phantom_runs(
            db, run_ids=reconcile_run_ids, journal_path=journal, job_reader=job_reader
        )
        print(f"  Reconcile:                  {result['reconcile'].get('status')}")
    if export_json:
        export_safe_json(export_json, result, config.known_secrets())
        print(f"[✓] Exported reliability report to {export_json}")
    return result


def run_key_recovery(
    config: Config,
    db: Database,
    *,
    scope: str = "all",
    file_ids: Optional[List[str]] = None,
    limit: int = 0,
    research: bool = False,
    execute_research: bool = False,
    apply: bool = False,
    approval_hash: str = "",
    journal: Optional[Path] = None,
    export_json: Optional[Path] = None,
    providers_override: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Plan, optionally research, and (separately approved) persist key recovery decisions."""
    from ..core.key_recovery import (
        apply_key_recovery,
        plan_key_recovery,
        research_key_candidates,
    )

    research_report: Optional[Dict[str, Any]] = None
    if research:
        research_report = research_key_candidates(
            config,
            db,
            file_ids=file_ids,
            scope=scope,
            limit=limit,
            providers_override=providers_override,
            # Research-only execution is an explicit exception to the global dry-run gate. It
            # persists candidate evidence only; apply/Sheet/Drive gates remain untouched.
            dry_run=bool(getattr(config, "dry_run", True)) and not execute_research,
            execute_research=bool(execute_research),
        )
    plan = (
        research_report.get("plan")
        if research_report and research_report.get("plan")
        else plan_key_recovery(config, db, scope=scope, file_ids=file_ids, limit=limit)
    )
    coverage = plan["coverage"]
    print("\n=== KEY RECOVERY PLAN (READ-ONLY) ===")
    print(f"  Scope:                      {plan['scope']}")
    print(f"  Tracks:                     {coverage['total']}")
    print(
        f"  Usable / provisional / conflict / missing: "
        f"{coverage['usable_total']} / {coverage['provisional']} / "
        f"{coverage['conflict']} / {coverage['missing']}"
    )
    usable_pct = coverage["usable_percent"]
    print(f"  Usable key coverage:        {f'{usable_pct:.1f}%' if usable_pct is not None else 'unknown'}")
    print(f"  Locked / verified:          {coverage['locked']} / {coverage['verified']}")
    print("  [i] Coverage is not accuracy. Accuracy needs labelled references (benchmark-key).")
    print(f"  Preview hash:               {plan['preview_hash']}")
    key_order = plan.get("capability_order") or []
    print(f"  Provider order:             {', '.join(key_order) if key_order else 'none configured'}")
    for item in plan["work"][:10]:
        print(
            f"  [~] {item['file_id'][:12]} {item['status']:11} "
            f"{item['current_key'] or '(none)':4} providers={','.join(item['providers']) or '-'}"
        )
    if len(plan["work"]) > 10:
        print(f"  ... {len(plan['work']) - 10} more work items")
    print("  [i] A missing key never blocks parent-genre routing.")
    if research_report is not None:
        print(
            f"  Research: providers={','.join(research_report.get('providers') or []) or '-'} "
            f"network_requests={research_report.get('network_requests', 0)} "
            f"writes={research_report.get('writes', 0)}"
        )
    payload: Dict[str, Any] = {"plan": plan, "research": research_report, "apply": None}
    if apply:
        payload["apply"] = apply_key_recovery(
            config, db, plan, approval_hash=approval_hash, journal_path=journal
        )
        result = payload["apply"]
        print("\n=== KEY RECOVERY APPLY ===")
        print(f"  Status:                     {result.get('status')}")
        print(f"  Applied / held / skipped:   {result.get('applied', 0)} / {result.get('held', 0)} / {result.get('skipped', 0)}")
        if result.get("reason"):
            print(f"  [!] {result['reason']}")
    elif not bool(getattr(config, "dry_run", True)):
        print("  [!] Preview only. Apply needs --apply --approval-hash <hash> --journal <path>.")
    if export_json:
        export_safe_json(export_json, payload, config.known_secrets())
        print(f"[✓] Exported key recovery report to {export_json}")
    return payload


def run_key_override(
    config: Config,
    db: Database,
    *,
    file_id: str = "",
    key: str = "",
    note: str = "",
    clear: bool = False,
    list_all: bool = False,
    export_json: Optional[Path] = None,
) -> Dict[str, Any]:
    """List, set or clear explicit manual key overrides (24 Camelot values)."""
    from ..core.camelot import CAMELOT_DROPDOWN_VALUES, camelot_to_musical
    from ..core.key_recovery import clear_key_override, key_override_report, set_key_override

    if list_all or (not file_id and not clear):
        report = key_override_report(db)
        print("\n=== MANUAL KEY LOCKS ===")
        print(f"  Locks:                      {report['count']}")
        for item in report["items"][:25]:
            print(f"  {item['file_id'][:12]} {item['key']:3} {item['musical_key']:9} {item['source']}")
        if report["count"] > 25:
            print(f"  ... {report['count'] - 25} more")
        print("  Valid values: " + " ".join(CAMELOT_DROPDOWN_VALUES))
        if export_json:
            export_safe_json(export_json, report, config.known_secrets())
        return report
    if clear:
        if not file_id:
            raise ValueError("--clear requires --file-id")
        result = clear_key_override(db, file_id)
        print(f"\n=== KEY OVERRIDE CLEARED ===\n  File: {file_id}\n  Cleared: {result['cleared']}")
        return result
    if not file_id or not key:
        raise ValueError("provide --file-id and --key, or --list, or --clear with --file-id")
    result = set_key_override(db, file_id, key, note=note)
    print("\n=== KEY OVERRIDE LOCKED ===")
    print(f"  File:                       {file_id}")
    print(f"  Key:                        {result['key']} ({result['musical_key']})")
    print("  [i] The override is USER_LOCKED and is never overwritten by a run.")
    if export_json:
        export_safe_json(export_json, result, config.known_secrets())
    return result


def run_key_sync(
    config: Config,
    db: Database,
    *,
    apply: bool = False,
    approval_hash: str = "",
    journal: Optional[Path] = None,
    write_sheet: bool = False,
    export_json: Optional[Path] = None,
    sheets_override: Optional[Any] = None,
    writer_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """Preview/apply explicit User Key selections and machine key columns."""
    from ..core.key_sync import apply_key_locks, apply_key_sheet_updates, build_key_sync_plan
    from ..services.sheets import _col_letter

    ro_sh = _resolve_sheets_service(config, sheets_override)
    if ro_sh is None:
        raise RuntimeError("Google authentication is required for key-sync.")
    header_row = ro_sh.fetch_header_row(config.sheet_id, "Tracks!1:1")
    last_col = _col_letter(max(27, len(header_row)))
    data_rows = ro_sh.fetch_master_rows(config.sheet_id, f"Tracks!A2:{last_col}")
    plan = build_key_sync_plan(
        db, config=config, headers=header_row, data_rows=data_rows, sheet_title="Tracks"
    )
    print("\n=== KEY SYNC (preview unless --apply) ===")
    print(f"  Rows / changes / holds:     {plan['counts']['machine_rows']} / {plan['counts']['changes']} / {plan['counts']['holds']}")
    print(f"  Unresolved rows:            {plan['counts']['unresolved']}")
    print(f"  Preview hash:               {plan['preview_hash']}")
    if plan["columns"]["missing_headers"]:
        print("  [i] Additive columns to install: " + ", ".join(plan["columns"]["missing_headers"]))
    for hold in plan["holds"][:10]:
        print(f"  [!] row {hold.get('row')}: {hold.get('action')} - {hold.get('reason')}")
    payload: Dict[str, Any] = {"plan": plan, "locks": None, "sheet": None}
    if apply:
        payload["locks"] = apply_key_locks(
            config, db, plan, approval_hash=approval_hash, journal_path=journal
        )
        print(f"  Locks applied:              {payload['locks'].get('applied', 0)} ({payload['locks'].get('status')})")
        if write_sheet:
            writer = writer_override or _resolve_controlled_sheets_service(config)
            payload["sheet"] = apply_key_sheet_updates(
                config, plan, writer, approval_hash=approval_hash, journal_path=journal
            )
            print(f"  Sheet cells written:        {payload['sheet'].get('written', 0)} ({payload['sheet'].get('status')})")
    else:
        print("  [i] Preview only. Apply needs --apply --approval-hash <hash> --journal <path>.")
        print(f"  [i] Machine column updates ready: {len(plan.get('suggestions') or [])} rows")
    if export_json:
        export_safe_json(export_json, payload, config.known_secrets())
        print(f"[✓] Exported key sync report to {export_json}")
    return payload


def run_vault_folder_plan(
    config: Config,
    db: Database,
    *,
    scope: str = "all",
    plan_path: Optional[Path] = None,
    mapping_path: Optional[Path] = None,
    export_json: Optional[Path] = None,
    drive_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """Plan canonical Vault destination folders (read-only; creates nothing)."""
    from ..core.vault_folders import plan_from_database, plan_from_route_plan

    drive = _resolve_drive_service(config, drive_override)
    mapping: Dict[str, Any] = {}
    if mapping_path is not None:
        mapping = json.loads(Path(mapping_path).read_text(encoding="utf-8"))
    existing: Dict[str, List[str]] = {}
    if drive is not None:
        existing = drive.get_children_folders(config.vault_folder_id)
    route_payload = json.loads(Path(plan_path).read_text(encoding="utf-8")) if plan_path is not None else None

    def _build(current_existing: Dict[str, List[str]]) -> Dict[str, Any]:
        if route_payload is not None:
            return plan_from_route_plan(
                route_payload,
                vault_folder_id=config.vault_folder_id,
                existing_folders=current_existing,
                recorded=db.get_vault_folder_creations(config.vault_folder_id),
                folder_mapping=mapping,
            )
        return plan_from_database(
            db,
            vault_folder_id=config.vault_folder_id,
            existing_folders=current_existing,
            folder_mapping=mapping,
            scope=scope,
        )

    plan = _build(existing)
    # Resolve existing subgenre folders only for canonical parents this plan actually mentions; a
    # full Vault walk would add unbounded Drive reads. The plan is rebuilt once with those children.
    if drive is not None:
        enriched = dict(existing)
        fetched = 0
        for item in plan["items"]:
            if int(item.get("depth") or 1) != 1 or not item.get("folder_id"):
                continue
            try:
                children = drive.get_children_folders(str(item["folder_id"]))
            except Exception:
                children = {}
            fetched += 1
            for child_name, child_ids in (children or {}).items():
                enriched[f"{item['folder_name']}/{child_name}"] = list(child_ids or [])
        if fetched:
            plan = _build(enriched)
    counts = plan["counts"]
    print("\n=== VAULT FOLDER PLAN (READ-ONLY) ===")
    print(f"  Records / destinations:     {counts['records']} / {counts['destinations']}")
    print(f"  Exists / create / conflict: {counts['exists']} / {counts['create']} / {counts['duplicate_conflicts']}")
    print(f"  Nested destinations:        {counts.get('nested', 0)}")
    if plan.get("mapping", {}).get("applied"):
        print(f"  Operator mappings applied:  {len(plan['mapping']['applied'])}")
    print(f"  Preview hash:               {plan['preview_hash']}")
    for item in plan["items"][:15]:
        print(
            f"  {item['status']:24} {item.get('path') or item['folder_name']:32} "
            f"depth={item.get('depth', 1)} files={item['file_count']}"
        )
    if counts["create"]:
        print("  [i] Creation requires --approve-folder-key for every planned folder and a journal.")
    if export_json:
        export_safe_json(export_json, plan, config.known_secrets())
        print(f"[✓] Exported folder plan to {export_json}")
    return plan


def run_vault_folder_execute(
    config: Config,
    db: Database,
    *,
    plan_path: Path,
    confirm_sha256: str,
    approve_folder_keys: Optional[List[str]] = None,
    journal: Optional[Path] = None,
    max_folders: int = 25,
    drive_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """Create exactly the approved canonical folders, once each."""
    from ..core.vault_folders import execute_folder_creation

    payload = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    drive = _resolve_drive_service(config, drive_override)
    result = execute_folder_creation(
        config,
        db,
        payload,
        drive,
        approval_hash=confirm_sha256,
        journal_path=journal,
        approve_folder_keys=approve_folder_keys,
        max_folders=max_folders,
    )
    print("\n=== VAULT FOLDER EXECUTE ===")
    print(f"  Status:                     {result.get('status')}")
    print(f"  Created / unknown:          {len(result.get('created') or [])} / {len(result.get('unknown') or [])}")
    if result.get("reason"):
        print(f"  [!] {result['reason']}")
    print("  [i] No file is moved here; moves remain a separately approved route execution.")
    return result
