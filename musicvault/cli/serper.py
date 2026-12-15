"""CLI handlers for Google Metadata Recovery (Serper, v2.2.10 candidate).

Strictly read-only toward production SQLite, Google Sheets and Google Drive. The default is an
offline dry-run with zero network calls and zero credits. Live discovery requires explicit
``--allow-network`` and a configured ``SERPER_API_KEY``. The API key is never printed or logged.
Raw responses/snippets are not cached, logged or exported while ``SERPER_TERMS_CLEARED`` is False.
"""
from __future__ import annotations

import pathlib
from typing import Any, Dict, List, Optional, Sequence

from .. import __version__
from ..core.exports import resolve_export_dir
from ..core.licensing import serper_retention_permitted, source_permissions_report
from ..core.live_progress import progress_operation
from ..core.serper_extract import FIELD_GROUPS, FIELD_NAMES, SERPER_EXTRACT_VERSION, inventory_report
from ..core.serper_pilot import (
    export_pilot_selection,
    select_pilot_tracks,
    write_ids_file,
)
from ..core.serper_workflow import (
    DEFAULT_NEGATIVE_TTL_SECONDS,
    DEFAULT_POSITIVE_TTL_SECONDS,
    SERPER_WORKFLOW_VERSION,
    SerperBudgetError,
    SerperBudgetStore,
    SerperLedger,
    run_serper_recovery_workflow,
)
from ..providers.serper import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_GL,
    DEFAULT_HL,
    DEFAULT_NUM,
    resolve_serper_credential,
)

AUTH_STOP_REASONS = ("auth_error", "missing_serper_api_key", "http_429_rate_limit", "quota_exceeded")
CAP_STOP_REASONS = ("credit_cap_reached", "budget_store_unreadable", "offline_mode")


def _load_ids_file(path: Optional[pathlib.Path | str]) -> List[str]:
    if not path:
        return []
    p = pathlib.Path(path)
    if not p.exists():
        raise FileNotFoundError(f"IDs file not found: {p}")
    return [
        line.strip()
        for line in p.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def _print_cumulative_budget(snapshot: Dict[str, Any]) -> None:
    if snapshot.get("error"):
        print(f"  Cumulative budget:     ERROR {snapshot.get('error')}")
        return
    print(
        f"  Cumulative budget:     benchmark={snapshot.get('benchmark')} cap={snapshot.get('cap')} "
        f"committed={snapshot.get('committed_credits')} remaining={snapshot.get('remaining_credits')} "
        f"(reported={snapshot.get('reported_credits')}, estimated={snapshot.get('estimated_credits')}, "
        f"uncertain={snapshot.get('uncertain_credits')}, manual_probes={snapshot.get('manual_probe_credits')})"
    )
    print(f"  Cumulative store:      {snapshot.get('path')} (persists across run IDs and export dirs)")


def run_serper_status(
    config: Any,
    *,
    export_dir: Optional[pathlib.Path | str] = None,
    http_transport: Any = None,
    benchmark: Optional[str] = None,
) -> Dict[str, Any]:
    """Show redacted Serper credential presence, opt-in flags, cache stats and zero-network policy."""
    del http_transport  # status never makes a network call
    raw_key, diag = resolve_serper_credential(config)
    del raw_key
    try:
        resolved_exp = resolve_export_dir(config=config, override=export_dir, create=False)
        ledger_dir = pathlib.Path(resolved_exp["path"]) / "serper_metadata_ledger"
        export_source = resolved_exp.get("source", "")
        # A configured export root that does not exist yet must not silently fall back to the
        # home cache: status would then report another run's ledger. Keep the configured path
        # and show that it is not created yet.
        configured_export = str(config.get("EXPORT_DIR", "") or "").strip()
        if configured_export and export_source != "configured" and not export_dir:
            ledger_dir = pathlib.Path(configured_export).expanduser() / "serper_metadata_ledger"
            export_source = "configured_missing"
    except RuntimeError:
        ledger_dir = pathlib.Path(str(getattr(config, "default_export_dir", "") or ".")) / "serper_metadata_ledger"
        export_source = "unavailable"
    ledger_exists = ledger_dir.exists()
    ledger = SerperLedger(ledger_dir)
    cache = ledger.load_cache() if (ledger_exists and serper_retention_permitted(config)) else {}
    if ledger_exists and not serper_retention_permitted(config):
        total_cached_reported = len(SerperLedger(ledger_dir).load_cache())
    else:
        total_cached_reported = len(cache)
    ledger_lines = 0
    if ledger_exists and ledger.ledger_path.exists():
        try:
            ledger_lines = sum(1 for line in ledger.ledger_path.read_text(encoding="utf-8").splitlines() if line.strip())
        except OSError:
            ledger_lines = 0
    checkpoints = len(list(ledger_dir.glob("checkpoint_*.json"))) if ledger_exists else 0
    total_cached = len(cache)
    negative_cached = sum(1 for v in cache.values() if isinstance(v, dict) and v.get("negative"))
    retention_ok = serper_retention_permitted(config)
    budget_store = SerperBudgetStore(config, benchmark=benchmark)
    try:
        budget_snapshot = budget_store.snapshot()
    except SerperBudgetError as exc:
        budget_snapshot = {"error": str(exc)[:160], "path": str(budget_store.path)}
    permissions = source_permissions_report(config)
    cleared_sources = [fam for fam, info in permissions.items() if any(
        (d or {}).get("permitted") for d in (info.get("decisions") or {}).values()
    )]
    print("\n=== GOOGLE METADATA RECOVERY / SERPER STATUS (READ-ONLY) ===")
    print("  Candidate version:     v2.2.10 label (package version preserved)")
    print(f"  Workflow policy:       {SERPER_WORKFLOW_VERSION}")
    print(f"  Extraction policy:     {SERPER_EXTRACT_VERSION}")
    print(f"  Feature flag:          SERPER_ENABLED={'True' if getattr(config, 'serper_enabled', False) else 'False'} (default off)")
    print(f"  Native research:       {'enabled by flag' if getattr(config, 'serper_enabled', False) else 'off until explicitly enabled'}")
    print(f"  API key status:        {'PRESENT' if diag.get('key_present') else 'MISSING'} (source={diag.get('source')}, value never shown)")
    print(f"  Terms clearance:       SERPER_TERMS_CLEARED={'True' if getattr(config, 'serper_terms_cleared', False) else 'False'} (required for persistent writes/retention)")
    print(
        "  Raw retention:         "
        + ("operator-asserted enabled" if retention_ok else "FAIL-CLOSED: no raw cache, snippet or excerpt stored/exported/reused")
    )
    print(f"  Per-source clearance:  {', '.join(cleared_sources) if cleared_sources else 'none (all Serper-discovered sources not cleared)'}")
    cap = int(getattr(config, "serper_max_credits", 25) or 25)
    print(f"  Per-run credit cap:    {cap} (reported/estimated/uncertain tracked separately; no invented balance)")
    print(f"  Search locale:         gl={config.get('SERPER_GL', DEFAULT_GL)} hl={config.get('SERPER_HL', DEFAULT_HL)} num={config.get('SERPER_NUM', DEFAULT_NUM)}")
    print(f"  Batch size default:    {config.get('SERPER_BATCH_SIZE', DEFAULT_BATCH_SIZE)} (owner pilot default 1; 1-25 bounded)")
    print(
        "  Cache TTL:             positive="
        f"{config.get('SERPER_CACHE_TTL_SECONDS', DEFAULT_POSITIVE_TTL_SECONDS)}s "
        f"negative={config.get('SERPER_NEGATIVE_CACHE_TTL_SECONDS', DEFAULT_NEGATIVE_TTL_SECONDS)}s"
    )
    print(f"  Local cache/ledger:    {total_cached} reusable cached ({negative_cached} negative), {total_cached_reported} on disk, {ledger_lines} ledger attempt(s), {checkpoints} checkpoint(s) in {ledger_dir}")
    print(f"  Export root source:    {export_source}")
    _print_cumulative_budget(budget_snapshot)
    print("  Network on status:     ZERO (offline status only)")
    print("  Sheet/Drive/AI writes: DISABLED (read-only recovery; no writes in this workflow)")
    print("  Default mode:          offline dry-run (zero network, zero credits, zero production writes)")
    print("  Live mode:             requires explicit --allow-network and SERPER_API_KEY")
    print("  Field groups:          " + ", ".join(f"{k}={len(v)}" for k, v in FIELD_GROUPS.items()))
    print("  Sheet-writable fields: bpm, key, genre, subgenre (other fields are evidence-only)")
    return {
        "credential_diagnostics": diag,
        "serper_enabled": bool(getattr(config, "serper_enabled", False)),
        "serper_terms_cleared": bool(getattr(config, "serper_terms_cleared", False)),
        "retention_permitted": retention_ok,
        "max_credits": cap,
        "cache_entries": total_cached,
        "cache_entries_on_disk": total_cached_reported,
        "negative_cache_entries": negative_cached,
        "ledger_attempts": ledger_lines,
        "checkpoints": checkpoints,
        "ledger_directory": str(ledger_dir),
        "cumulative_budget": budget_snapshot,
        "source_permissions": permissions,
        "workflow_version": SERPER_WORKFLOW_VERSION,
        "extract_version": SERPER_EXTRACT_VERSION,
        "field_inventory": inventory_report(),
        "network_calls": 0,
    }


def run_serper_budget(
    config: Any,
    *,
    benchmark: Optional[str] = None,
    export_dir: Optional[pathlib.Path | str] = None,
    add_probes: Sequence[str] = (),
    probe_note: str = "",
    set_cap: Optional[int] = None,
) -> Dict[str, Any]:
    """Show or reconcile the durable cumulative credit budget (offline, zero network)."""
    del export_dir  # budget lives in the config directory, never in an export directory
    store = SerperBudgetStore(config, benchmark=benchmark)
    try:
        if set_cap is not None:
            store.set_cap(int(set_cap))
        for raw in add_probes or ():
            text = str(raw or "").strip()
            if not text:
                continue
            if ":" not in text:
                raise ValueError(f"probe must be LABEL:CREDITS, got {text!r}")
            label, credits_text = text.rsplit(":", 1)
            try:
                credits = int(credits_text.strip())
            except ValueError as exc:
                raise ValueError(f"probe credits must be an integer, got {credits_text!r}") from exc
            if credits < 0:
                raise ValueError("probe credits cannot be negative")
            store.record_manual_probe(label.strip() or "manual_probe", credits, note=probe_note)
        snapshot = store.snapshot()
    except (SerperBudgetError, ValueError) as exc:
        print(f"[!] Serper budget error: {config.redact(str(exc))}")
        return {"error": str(exc), "path": str(store.path), "network_calls": 0}
    print("\n=== GOOGLE METADATA RECOVERY / CUMULATIVE CREDIT BUDGET (READ-ONLY, NO NETWORK) ===")
    _print_cumulative_budget(snapshot)
    probes = snapshot.get("manual_probes") or []
    if probes:
        print("  Manual probes reconciled:")
        for probe in probes:
            print(f"    - {probe.get('label')}: {probe.get('credits')} credit(s) at {probe.get('utc')}" + (f" ({probe.get('note')})" if probe.get("note") else ""))
    print("  Network/credits used by this command: 0")
    print()
    return {**snapshot, "network_calls": 0}


def serper_research_exit_code(result: Dict[str, Any]) -> int:
    """Meaningful exit code: 0 ran, 1 research stopped on a gate, 2 export failure.

    Existing dry-run/offline exit contract stays 0. Report export is tracked separately from
    research success.
    """
    manifest = result.get("manifest") or {}
    progress = manifest.get("progress") or {}
    exported = result.get("exported_files") or {}
    export_status = str(exported.get("export_status") or (manifest.get("report") or {}).get("export_status") or "")
    stop_reason = str(progress.get("stop_reason") or "")
    if exported.get("error") or export_status == "failed":
        return 2
    if stop_reason in AUTH_STOP_REASONS or stop_reason in CAP_STOP_REASONS:
        return 1
    if manifest.get("policy", {}).get("network_enabled") and stop_reason:
        return 1
    return 0


def _print_serper_summary(result: Dict[str, Any]) -> None:
    manifest = result.get("manifest") or {}
    progress = manifest.get("progress") or {}
    credits = progress.get("credits") or {}
    cred = manifest.get("credential") or {}
    policy = manifest.get("policy") or {}
    taxonomy = progress.get("hold_taxonomy") or {}
    cumulative = progress.get("cumulative_budget") or {}
    print("\n=== GOOGLE METADATA RECOVERY (SERPER, READ-ONLY) ===")
    print(f"  Run ID:                {manifest.get('run_id')}")
    print(
        "  Mode:                  "
        + ("LIVE (bounded network)" if policy.get("network_enabled") else ("OFFLINE/REPLAY" if policy.get("offline") else "DRY-RUN (zero network)"))
    )
    print(f"  API key:               {'PRESENT' if cred.get('key_present') else 'MISSING'} (value never shown)")
    print(f"  Fields/scope/limit:    {policy.get('fields_filter')} / {policy.get('scope')} / {policy.get('limit')} | batch_size={policy.get('batch_size')}")
    print(f"  Raw retention:         {policy.get('raw_response_retention')} (terms_cleared={policy.get('terms_cleared')})")
    print(f"  Eligible / planned:    {progress.get('eligible_tracks', 0)} eligible, {progress.get('planned_tracks', 0)} planned queries={progress.get('planned_queries', 0)}")
    print(f"  Cache / attempts:      {progress.get('cached_queries', 0)} cached, {progress.get('attempted_queries', 0)} sent")
    print(f"  Completed tracks:      {progress.get('completed_tracks', 0)}")
    print(
        "  Evidence:              "
        f"accepted_for_evaluation={progress.get('accepted_for_evaluation', 0)}, "
        f"requested={progress.get('requested_accepted_fields', 0)}, "
        f"corroborative={progress.get('corroborative_accepted_fields', 0)}, "
        f"newly_recovered_candidates={progress.get('newly_recovered_candidate_fields', 0)}, "
        f"evidence_only={progress.get('evidence_only_fields', 0)}"
    )
    print(
        "  Holds/counters:        "
        f"terms_held={progress.get('terms_held_fields', 0)}, conflicts={progress.get('conflicts', 0)}, "
        f"other_held={progress.get('held_fields', 0)}, sheet_plan_eligible={progress.get('sheet_plan_eligible_fields', 0)}, "
        f"durable_new=0, sheet_ready={progress.get('sheet_ready_fields', 0)}"
    )
    if any(taxonomy.values()):
        print(
            "  Hold taxonomy:         "
            + ", ".join(f"{k}={v}" for k, v in taxonomy.items() if v)
        )
    print(f"  BPM/Key candidates:    bpm={progress.get('bpm_candidates', 0)}, key={progress.get('key_candidates', 0)}")
    print(
        "  Credits (this run):    "
        f"reported={credits.get('reported_credits', 0)}, estimated={credits.get('estimated_credits', 0)}, "
        f"uncertain={credits.get('uncertain_credits', 0)}, reserved={credits.get('reserved', 0)}, "
        f"cap={credits.get('max_credits', 0)}, remaining_budget_estimate={credits.get('remaining_budget_estimate', 0)}"
    )
    print("  Account balance:       not exposed by Serper API (no balance invented)")
    if cumulative:
        _print_cumulative_budget(cumulative)
    if progress.get("stop_reason"):
        print(f"  Stop reason:           {progress.get('stop_reason')}")
        if progress.get("budget_store_error"):
            print(f"  Budget store error:    {progress.get('budget_store_error')}")
    if policy.get("dry_run"):
        print("  Network/credits:       ZERO (dry-run; planned queries were not sent)")
    print("  Sheet/Drive writes:    0 | AI calls: 0 | Acoustic calls: 0")
    per_field = progress.get("per_field") or {}
    if any(v.get("candidates") for v in per_field.values()):
        print("  Per-field candidates:  " + ", ".join(f"{k}={v.get('candidates', 0)}" for k, v in per_field.items() if v.get("candidates")))
    results = result.get("results") or []
    if results:
        print("  Per-track results:")
        for item in results[:25]:
            ident = item.get("identity") or {}
            label = " - ".join(p for p in (str(ident.get("artist") or ""), str(ident.get("title") or "")) if p) or "(identity)"
            accepted = ", ".join(item.get("accepted_fields") or []) or "-"
            evidence_only = ", ".join(item.get("evidence_only_fields") or []) or "-"
            holds = ", ".join(item.get("held_fields") or item.get("conflicts") or []) or "-"
            print(f"    - {label}: {item.get('status')} (accepted={accepted}; evidence_only={evidence_only}; holds={holds})")
            if item.get("reason"):
                print(f"      reason: {item.get('reason')}")
            if item.get("reason_detail"):
                print(f"      detail: {item.get('reason_detail')}")
        if len(results) > 25:
            print(f"    ... {len(results) - 25} more row(s) in export")
    held = result.get("held_tracks") or []
    if held:
        print(f"  Held/skipped items:    {len(held)} (see export for per-ID reasons)")
    # Export section: print real paths returned by write_export_pair, never blank placeholders.
    exported = result.get("exported_files") or {}
    report = manifest.get("report") or {}
    if exported or report.get("export_requested"):
        print("  Export:")
        if not exported:
            print("    status: NOT REQUESTED (no export written)")
        elif exported.get("error"):
            print(f"    status: FAILED ({exported.get('error')})")
            print(f"    directory: {exported.get('directory') or '-'}")
        else:
            status = str(exported.get("export_status") or "unknown")
            print(f"    status: {status.upper()}" + (" (report delivered; research success is independent)" if status in ("success", "partial") else ""))
            print(
                f"    directory: {exported.get('directory') or '-'} "
                f"(source={exported.get('directory_source') or '-'}, verified={exported.get('directory_verified')})"
            )
            json_path = exported.get("json_path") or ""
            if json_path:
                print(f"    json: {json_path} [{exported.get('json_status')}]")
            else:
                print("    json: NOT WRITTEN")
            csv_path = exported.get("csv_path") or ""
            if csv_path:
                print(f"    csv:  {csv_path} [{exported.get('csv_status')}]")
            else:
                reason = exported.get("csv_reason") or exported.get("csv_status") or "not written"
                print(f"    csv:  not written ({reason})")
            print(f"    manifest: {exported.get('manifest_status') or ('updated' if exported.get('manifest_updated') else 'not updated')}")
            print(f"    readback_verified: {exported.get('readback_verified')} | issues: {', '.join(exported.get('issues') or []) or 'none'}")
            if exported.get("latest_pointer"):
                print(f"    latest_pointer: {exported.get('latest_pointer')}")
        print(f"  Report exported:       {'YES' if report.get('exported') else 'NO'} (export_status={report.get('export_status')})")
    print()


@progress_operation("Google metadata recovery (Serper, read-only)", operation_name="serper_research")
def run_serper_research(
    config: Any,
    db: Any,
    *,
    fields: str = "all",
    scope: str = "all",
    limit: int = 10,
    file_ids: Optional[Sequence[str]] = None,
    ids_file: Optional[pathlib.Path | str] = None,
    include_disputed: bool = False,
    missing_only: bool = True,
    allow_network: bool = False,
    offline: bool = False,
    dry_run: bool = False,
    refresh_cache: bool = False,
    cache_replay: bool = False,
    max_credits: Optional[int] = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    resume: Optional[str] = None,
    export: bool = True,
    export_dir: Optional[pathlib.Path | str] = None,
    http_transport: Any = None,
    sleep_fn: Any = None,
    benchmark: Optional[str] = None,
) -> Dict[str, Any]:
    """Run dry-run/offline/live bounded Serper metadata recovery; never writes production data."""
    del missing_only  # missing fields are always the default; disputed adds explicitly
    selected = [str(f).strip() for f in (file_ids or []) if str(f).strip()]
    if ids_file:
        selected.extend(_load_ids_file(ids_file))
    selected_clean = selected or None
    if cache_replay:
        offline = True
    effective_dry = bool(dry_run) or (not allow_network and not cache_replay)
    if allow_network and not effective_dry:
        offline = False
    result = run_serper_recovery_workflow(
        db,
        config,
        fields=fields,
        scope=scope,
        limit=limit,
        file_ids=selected_clean,
        include_disputed=bool(include_disputed),
        allow_network=bool(allow_network),
        offline=bool(offline),
        dry_run=effective_dry,
        refresh_cache=bool(refresh_cache),
        cache_replay=bool(cache_replay),
        max_credits=max_credits,
        batch_size=batch_size,
        export=bool(export),
        export_dir=export_dir,
        run_id=str(resume).strip() if resume else None,
        http_transport=http_transport,
        sleep_fn=sleep_fn,
        app_version=__version__,
        benchmark=benchmark,
    )
    _print_serper_summary(result)
    return result


def _print_pilot_selection(report: Dict[str, Any], *, ids_path: str = "", exported: Optional[Dict[str, Any]] = None) -> None:
    scope = report.get("available_scope") or {}
    print("\n=== STAGE D PILOT SELECTION (READ-ONLY, ZERO NETWORK, ZERO CREDITS) ===")
    print(f"  Version:               {report.get('version')}")
    print(
        "  Available scope:       "
        f"eligible={scope.get('eligible_tracks')}, held={scope.get('held_tracks')}, "
        f"roles={scope.get('eligible_roles')}, editions={scope.get('eligible_editions')}"
    )
    print(
        "  Filters:               "
        f"excluded_by_id={scope.get('excluded_by_explicit_id')}, duplicates_removed={scope.get('duplicates_removed')}, "
        f"after_exclusion={scope.get('candidates_after_exclusion')}"
    )
    print(f"  Selected exact IDs:    {scope.get('selected')}")
    if scope.get("shortfall_vs_limit"):
        print(f"  Shortfall:             {scope.get('shortfall_vs_limit')} - {scope.get('shortfall_note')}")
    for entry in report.get("selection") or []:
        print(
            f"    {entry.get('rank'):>2}. {entry.get('file_id')} | {entry.get('role')} | "
            f"{entry.get('artist')} - {entry.get('title')} | fields={','.join(entry.get('requested_fields') or [])} | "
            f"genre={entry.get('genre')} | edition={entry.get('edition')} | "
            f"previous_failure={entry.get('previous_failure')} | query_guard={entry.get('query_guard')}"
        )
    legacy = report.get("legacy_regression_optional") or []
    if legacy:
        print("  Optional separate legacy classification regression (NOT in BPM/key sample):")
        for item in legacy:
            print(
                f"    - {item.get('file_id')} found={item.get('found_in_db')} "
                f"{item.get('artist')} - {item.get('title')}: {item.get('note')}"
            )
    if ids_path:
        print(f"  IDs file written:      {ids_path} (exact IDs, one per line)")
    if exported:
        if exported.get("error"):
            print(f"  Selection export:      FAILED ({exported.get('error')})")
        else:
            print(f"  Selection export:      {exported.get('json_path')} (csv={exported.get('csv_path') or 'no rows'})")
    print("  Network/credits used:  0")
    print()


@progress_operation("Stage D pilot selection (Serper, read-only)", operation_name="serper_pilot_select")
def run_serper_pilot_select(
    config: Any,
    db: Any,
    *,
    limit: int = 25,
    scope: str = "all",
    fields: str = "bpm-key",
    exclude_ids: Optional[Sequence[str]] = None,
    exclude_file: Optional[pathlib.Path | str] = None,
    legacy_regression_ids: Optional[Sequence[str]] = None,
    ids_file_out: Optional[pathlib.Path | str] = None,
    export: bool = True,
    export_dir: Optional[pathlib.Path | str] = None,
) -> Dict[str, Any]:
    """Validated read-only Stage D selection tool. Never invents IDs and never calls the network."""
    excludes = [str(x).strip() for x in (exclude_ids or []) if str(x).strip()]
    if exclude_file:
        excludes.extend(_load_ids_file(exclude_file))
    try:
        report = select_pilot_tracks(
            db,
            config,
            limit=limit,
            scope=scope,
            fields=fields,
            exclude_ids=excludes,
            legacy_regression_ids=legacy_regression_ids or (),
            extra_forbidden_tokens=[
                str(getattr(config, "sheet_id", "") or ""),
                str(getattr(config, "source_folder_id", "") or ""),
                str(getattr(config, "vault_folder_id", "") or ""),
            ],
        )
    except Exception as exc:  # noqa: BLE001 - report selection failure explicitly
        print(f"[!] Pilot selection failed: {config.redact(type(exc).__name__ + ': ' + str(exc))}")
        return {"error": f"{type(exc).__name__}: {exc}", "selection": [], "available_scope": {}}
    ids_path = ""
    ids_error = ""
    if ids_file_out:
        try:
            target = write_ids_file(ids_file_out, report.get("selection") or [])
            ids_path = str(target)
        except Exception as exc:  # noqa: BLE001 - never overwrite; surface error
            ids_error = f"{type(exc).__name__}: {exc}"
    exported: Optional[Dict[str, Any]] = None
    if export:
        try:
            exported = export_pilot_selection(
                report,
                config=config,
                directory=export_dir,
                version=__version__,
            )
        except Exception as exc:  # noqa: BLE001
            exported = {"error": config.redact(str(exc))[:300]}
    report["ids_file"] = ids_path
    report["ids_file_error"] = ids_error
    report["exported_files"] = exported or {}
    report["query_guard_failures"] = sum(
        1 for e in (report.get("selection") or []) if str(e.get("query_guard") or "").startswith("failed")
    )
    _print_pilot_selection(report, ids_path=ids_path, exported=exported)
    if ids_error:
        print(f"[!] IDs file not written: {ids_error}")
    return report


def run_serper_import(
    config: Any,
    *,
    report_path: pathlib.Path | str,
    snapshot_db_path: pathlib.Path | str,
    file_ids: Optional[Sequence[str]] = None,
    apply: bool = False,
    confirm_sha256: str = "",
) -> Dict[str, Any]:
    """Preview/apply approved Serper evidence on one isolated SQLite snapshot (local only)."""
    from ..core.serper_import import import_serper_evidence

    snap = pathlib.Path(snapshot_db_path).expanduser().resolve()
    prod = pathlib.Path(str(getattr(config, "db_path", "") or "")).expanduser().resolve()
    if snap == prod:
        print("HOLD: refusing to import into the production/config database.")
        print("Pass an isolated snapshot copied for this test with --db PATH; no file was changed.")
        return {"status": "refused", "error": "production_database_refused", "network_calls": 0}
    if not snap.is_file():
        print(f"HOLD: isolated snapshot database not found: {snap}")
        return {"status": "refused", "error": "snapshot_not_found", "network_calls": 0}
    result = import_serper_evidence(
        config,
        report_path=report_path,
        snapshot_path=snap,
        file_ids=file_ids,
        apply=bool(apply),
        confirm_sha256=confirm_sha256,
    )
    print("\n=== SERPER EVIDENCE IMPORT / REPLAY (ISOLATED SNAPSHOT, LOCAL ONLY) ===")
    print(f"  Mode:                   {result.get('mode')} (preview default; apply requires exact digest)")
    print(f"  Status:                 {result.get('status')}")
    if result.get("error"):
        print(f"  Error:                  {result.get('error')}")
    print(f"  Report ID:              {result.get('report_id') or '-'}")
    print(f"  Report digest:          {result.get('report_digest') or '-'}")
    print(f"  Isolated snapshot:      {result.get('snapshot_path') or '-'}")
    print(f"  Production mutation:    {result.get('production_mutation')} | Sheet writes: {result.get('sheet_writes')} | Drive moves: {result.get('drive_moves')}")
    print(f"  Network/AI/acoustic:    {result.get('network_calls')}/{result.get('ai_calls')}/{result.get('acoustic_calls')}")
    counts = result.get("counts") or {}
    if counts:
        print(
            "  Counts:                 "
            f"items={counts.get('report_items', 0)}, validated={counts.get('validated_items', 0)}, "
            f"rejected={counts.get('rejected_items', 0)}, already_imported={counts.get('already_imported_items', 0)}, "
            f"candidate_groups_written={counts.get('candidate_groups_written', 0)}, "
            f"durable_written={counts.get('durable_decisions_written', 0)}, "
            f"accepted_fields={counts.get('accepted_fields_in_authority', 0)}, "
            f"sheet_plan_ready={counts.get('sheet_plan_ready_fields', 0)}, "
            f"parent_route_ready={counts.get('parent_routing_eligible_tracks', 0)}"
        )
    accepted = result.get("accepted") or []
    if accepted:
        print("  Accepted evidence:")
        for row in accepted[:25]:
            print(
                f"    - {row.get('file_id')} {row.get('field')}={row.get('value')} "
                f"family={row.get('source_family')} evidence_id={row.get('evidence_id')} "
                f"outcome={row.get('resolver_outcome') or '-'}"
            )
    rejected = result.get("rejected") or []
    if rejected:
        print("  Rejected evidence (reason codes only; no snippets):")
        for row in rejected[:25]:
            print(
                f"    - item#{row.get('index')} {row.get('file_id') or '-'} "
                f"{row.get('field') or '-'}: {row.get('reason')}"
            )
    planner = result.get("planner") or {}
    if planner:
        print(
            "  Planner:                "
            f"target_writes={planner.get('target_write_proposals', 0)}, "
            f"target_holds={planner.get('target_hold_proposals', 0)}, "
            f"full_writes={planner.get('planner_writes_full', 0)}, "
            f"parent_routing_eligible_tracks={planner.get('parent_routing_eligible_tracks', 0)}"
        )
    print("  Sheet/Drive writes:     0 | AI calls: 0 | Acoustic calls: 0 | Raw snippets stored: 0")
    print("  Next step for apply:    re-run with --apply --confirm-sha256 <report_digest> on the isolated snapshot copy")
    print()
    return result
