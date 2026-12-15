"""CLI handlers for Google Metadata Recovery (Serper, v2.2.10 candidate).

Strictly read-only toward production SQLite, Google Sheets and Google Drive. The default is an
offline dry-run with zero network calls and zero credits. Live discovery requires explicit
``--allow-network`` and a configured ``SERPER_API_KEY``. The API key is never printed or logged.
"""
from __future__ import annotations

import pathlib
from typing import Any, Dict, List, Optional, Sequence

from .. import __version__
from ..core.exports import resolve_export_dir
from ..core.live_progress import progress_operation
from ..core.serper_extract import FIELD_GROUPS, FIELD_NAMES, SERPER_EXTRACT_VERSION, inventory_report
from ..core.serper_workflow import (
    DEFAULT_NEGATIVE_TTL_SECONDS,
    DEFAULT_POSITIVE_TTL_SECONDS,
    SERPER_WORKFLOW_VERSION,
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


def run_serper_status(
    config: Any,
    *,
    export_dir: Optional[pathlib.Path | str] = None,
    http_transport: Any = None,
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
    cache = ledger.load_cache() if ledger_exists else {}
    ledger_lines = 0
    if ledger_exists and ledger.ledger_path.exists():
        try:
            ledger_lines = sum(1 for line in ledger.ledger_path.read_text(encoding="utf-8").splitlines() if line.strip())
        except OSError:
            ledger_lines = 0
    checkpoints = len(list(ledger_dir.glob("checkpoint_*.json"))) if ledger_exists else 0
    total_cached = len(cache)
    negative_cached = sum(1 for v in cache.values() if isinstance(v, dict) and v.get("negative"))
    print("\n=== GOOGLE METADATA RECOVERY / SERPER STATUS (READ-ONLY) ===")
    print("  Candidate version:     v2.2.10 label (package version preserved)")
    print(f"  Workflow policy:       {SERPER_WORKFLOW_VERSION}")
    print(f"  Extraction policy:     {SERPER_EXTRACT_VERSION}")
    print(f"  Feature flag:          SERPER_ENABLED={'True' if getattr(config, 'serper_enabled', False) else 'False'} (default off)")
    print(f"  Native research:       {'enabled by flag' if getattr(config, 'serper_enabled', False) else 'off until explicitly enabled'}")
    print(f"  API key status:        {'PRESENT' if diag.get('key_present') else 'MISSING'} (source={diag.get('source')}, value never shown)")
    print(f"  Terms clearance:       SERPER_TERMS_CLEARED={'True' if getattr(config, 'serper_terms_cleared', False) else 'False'} (required for permanent Sheet writes via underlying sources)")
    cap = int(getattr(config, "serper_max_credits", 25) or 25)
    print(f"  Per-run credit cap:    {cap} (reported/estimated/uncertain tracked separately; no invented balance)")
    print(f"  Search locale:         gl={config.get('SERPER_GL', DEFAULT_GL)} hl={config.get('SERPER_HL', DEFAULT_HL)} num={config.get('SERPER_NUM', DEFAULT_NUM)}")
    print(f"  Batch size default:    {config.get('SERPER_BATCH_SIZE', DEFAULT_BATCH_SIZE)} (1-25 bounded)")
    print(
        "  Cache TTL:             positive="
        f"{config.get('SERPER_CACHE_TTL_SECONDS', DEFAULT_POSITIVE_TTL_SECONDS)}s "
        f"negative={config.get('SERPER_NEGATIVE_CACHE_TTL_SECONDS', DEFAULT_NEGATIVE_TTL_SECONDS)}s"
    )
    print(f"  Local cache/ledger:    {total_cached} cached ({negative_cached} negative), {ledger_lines} ledger attempt(s), {checkpoints} checkpoint(s) in {ledger_dir}")
    print(f"  Export root source:    {export_source}")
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
        "max_credits": cap,
        "cache_entries": total_cached,
        "negative_cache_entries": negative_cached,
        "ledger_attempts": ledger_lines,
        "checkpoints": checkpoints,
        "ledger_directory": str(ledger_dir),
        "workflow_version": SERPER_WORKFLOW_VERSION,
        "extract_version": SERPER_EXTRACT_VERSION,
        "field_inventory": inventory_report(),
        "network_calls": 0,
    }


def _print_serper_summary(result: Dict[str, Any]) -> None:
    manifest = result.get("manifest") or {}
    progress = manifest.get("progress") or {}
    credits = progress.get("credits") or {}
    cred = manifest.get("credential") or {}
    policy = manifest.get("policy") or {}
    print("\n=== GOOGLE METADATA RECOVERY (SERPER, READ-ONLY) ===")
    print(f"  Run ID:                {manifest.get('run_id')}")
    print(
        "  Mode:                  "
        + ("LIVE (bounded network)" if policy.get("network_enabled") else ("OFFLINE/REPLAY" if policy.get("offline") else "DRY-RUN (zero network)"))
    )
    print(f"  API key:               {'PRESENT' if cred.get('key_present') else 'MISSING'} (value never shown)")
    print(f"  Fields/scope/limit:    {policy.get('fields_filter')} / {policy.get('scope')} / {policy.get('limit')}")
    print(f"  Eligible / planned:    {progress.get('eligible_tracks', 0)} eligible, {progress.get('planned_tracks', 0)} planned queries={progress.get('planned_queries', 0)}")
    print(f"  Cache / attempts:      {progress.get('cached_queries', 0)} cached, {progress.get('attempted_queries', 0)} sent")
    print(f"  Completed tracks:      {progress.get('completed_tracks', 0)}")
    print(
        "  Evidence:              "
        f"accepted={progress.get('accepted_by_resolver', 0)}, evidence_only={progress.get('evidence_only_fields', 0)}, "
        f"conflicts={progress.get('conflicts', 0)}, held_fields={progress.get('held_fields', 0)}, "
        f"sheet_plan_eligible={progress.get('sheet_plan_eligible_fields', 0)}"
    )
    print(f"  BPM/Key candidates:    bpm={progress.get('bpm_candidates', 0)}, key={progress.get('key_candidates', 0)}")
    print(
        "  Credits:               "
        f"reported={credits.get('reported_credits', 0)}, estimated={credits.get('estimated_credits', 0)}, "
        f"uncertain={credits.get('uncertain_credits', 0)}, reserved={credits.get('reserved', 0)}, "
        f"cap={credits.get('max_credits', 0)}, remaining_budget_estimate={credits.get('remaining_budget_estimate', 0)}"
    )
    print("  Account balance:       not exposed by Serper API (no balance invented)")
    if progress.get("stop_reason"):
        print(f"  Stop reason:           {progress.get('stop_reason')}")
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
        if len(results) > 25:
            print(f"    ... {len(results) - 25} more row(s) in export")
    held = result.get("held_tracks") or []
    if held:
        print(f"  Held/skipped items:    {len(held)} (see export for per-ID reasons)")
    exported = result.get("exported_files") or {}
    if exported:
        print("  Export:")
        for key in ("json", "csv", "manifest"):
            val = exported.get(key)
            if val:
                print(f"    {key}: {val}")
        if exported.get("error"):
            print(f"    error: {exported.get('error')}")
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
    )
    _print_serper_summary(result)
    return result
