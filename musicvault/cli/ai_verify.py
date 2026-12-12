"""CLI handlers for OpenRouter AI Key Recovery (``ai-status`` and ``ai-verify``).

Strictly read-only toward production SQLite, Google Sheets, and Google Drive.
Default mode is offline preview (zero network calls); live free-only OpenRouter requests
require explicit ``--allow-network`` opt-in.
"""
from __future__ import annotations

import pathlib
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .. import __version__
from ..core.ai_key_evidence import MODE_EVIDENCE_REVIEW, MODE_INDEPENDENT_DISCOVERY
from ..core.ai_key_workflow import run_ai_verify_workflow
from ..core.ai_retrieval import DEFAULT_MAX_RETRIEVAL_CALLS, inspect_retrieval_routes
from ..core.coverage import _disabled_families
from ..core.exports import resolve_export_dir
from ..core.licensing import resolve_cleared_families
from ..core.live_progress import progress_operation
from ..core.openrouter_adapter import (
    ALLOWED_FREE_MODELS,
    DATA_POLICY_DISCLOSURE,
    DEFAULT_FREE_MODEL,
    DEFAULT_MAX_OUTPUT_TOKENS,
    DEFAULT_PILOT_MAX_REQUESTS,
    KEY_REMEDIATION_CMD,
    OpenRouterClient,
    OpenRouterLedger,
    resolve_openrouter_credential,
)


def _load_ids_file(path: Optional[pathlib.Path | str]) -> List[str]:
    if not path:
        return []
    p = pathlib.Path(path)
    if not p.exists():
        raise FileNotFoundError(f"IDs file not found: {p}")
    return [line.strip() for line in p.read_text(encoding="utf-8").splitlines() if line.strip() and not line.strip().startswith("#")]


def run_ai_status(
    config: Any,
    *,
    check_quota: bool = False,
    discover_models: bool = False,
    allow_file_fallback: bool = False,
    secret_file: Optional[pathlib.Path | str] = None,
    export_dir: Optional[pathlib.Path | str] = None,
    http_transport: Any = None,
) -> Dict[str, Any]:
    """Display redacted OpenRouter credential diagnostics, free-only policy, retrieval routes, and cache stats."""
    raw_key, diag = resolve_openrouter_credential(
        secret_file=secret_file,
        allow_file_fallback=allow_file_fallback,
    )
    resolved_exp = resolve_export_dir(config=config, override=export_dir, create=False)
    ledger_dir = pathlib.Path(resolved_exp["path"]) / "ai_key_recovery_ledger"
    ledger = OpenRouterLedger(ledger_dir) if ledger_dir.exists() else None
    cache_count = len(ledger.load_cache()) if ledger else 0
    ledger_count = len(ledger.read_ledger()) if ledger else 0

    cleared_fams, _ = resolve_cleared_families(config)
    disabled_fams = set(_disabled_families(config))
    key_routes = inspect_retrieval_routes(
        config, field="key", cleared_families=cleared_fams, disabled_families=disabled_fams
    )

    quota_res: Optional[Dict[str, Any]] = None
    models_res: Optional[Dict[str, Any]] = None
    if check_quota or discover_models:
        if check_quota and not raw_key:
            quota_res = {"ok": False, "error": "OPENROUTER_API_KEY not set (no network call made)"}
        else:
            client = OpenRouterClient(
                api_key=raw_key,
                model_id=DEFAULT_FREE_MODEL,
                http_transport=http_transport,
            )
            if check_quota:
                quota_res = client.check_quota()
            if discover_models:
                models_res = client.discover_free_models(
                    ledger=OpenRouterLedger(ledger_dir) if ledger_dir.parent.exists() else None,
                    refresh=True,
                )

    print("\n=== OPENROUTER AI KEY VERIFIER STATUS (READ-ONLY) ===")
    print(f"  Enabled by default:    False (explicit opt-in required)")
    print(f"  Inference policy:      free-only (0 paid fallback, 0 paid web tools)")
    print(f"  Default free model:    {DEFAULT_FREE_MODEL}")
    print(f"  Fallback free list:    {', '.join(ALLOWED_FREE_MODELS)}")
    print(f"  API key status:        {'PRESENT' if diag['key_present'] else 'MISSING'}  (source={diag['source']})")
    if diag.get("fingerprint"):
        print(f"  Key fingerprint:       {diag['fingerprint']} (redacted)")
    if diag.get("error"):
        print(f"  Credential note:       {diag['error']}")
    print(f"  Safe setup command:    {KEY_REMEDIATION_CMD}")
    print(f"  Local cache/ledger:    {cache_count} cached item(s), {ledger_count} ledger attempt(s) in {ledger_dir}")
    active_key_names = [r["provider"] for r in (key_routes.get("active_routes") or [])]
    print(
        f"  Mode B key routes:     {', '.join(active_key_names) if active_key_names else 'NONE CONFIGURED (blocked)'}"
    )
    if quota_res is not None:
        if quota_res.get("ok"):
            print(
                f"  Account quota:         is_free_tier={quota_res.get('is_free_tier')}  "
                f"daily_limit={quota_res.get('daily_request_limit')}  "
                f"remaining={quota_res.get('daily_requests_remaining')}  "
                f"policy={quota_res.get('quota_policy')}  "
                f"checked={quota_res.get('checked_utc')}"
            )
        else:
            print(f"  Account quota check:   FAILED ({quota_res.get('error')})")
    if models_res is not None:
        if models_res.get("ok"):
            vids = [m["model_id"] for m in (models_res.get("verified_models") or [])]
            print(
                f"  Live free catalogue:   {len(vids)} verified structured-output free model(s) "
                f"(out of {models_res.get('free_models_seen', 0)} free seen): {', '.join(vids[:8]) or 'none'}"
            )
        else:
            print(f"  Live free catalogue:   FAILED ({models_res.get('error')})")
    print(f"  Data policy notice:    {DATA_POLICY_DISCLOSURE}")
    hard_failure = bool(
        (quota_res is not None and not quota_res.get("ok"))
        or (models_res is not None and not models_res.get("ok"))
    )
    return {
        "credential_diagnostics": diag,
        "cache_entries": cache_count,
        "ledger_attempts": ledger_count,
        "quota": quota_res,
        "models_catalogue": models_res,
        "retrieval_routes_key": key_routes,
        "free_only": True,
        "allowed_free_models": list(ALLOWED_FREE_MODELS),
        "hard_failure": hard_failure,
    }


@progress_operation("AI key verification (read-only)", operation_name="ai_verify")
def run_ai_verify(
    config: Any,
    db: Any,
    *,
    field: str = "key",
    scope: str = "all",
    limit: int = DEFAULT_PILOT_MAX_REQUESTS,
    file_ids: Optional[Sequence[str]] = None,
    ids_file: Optional[pathlib.Path | str] = None,
    missing_only: bool = False,
    conflicts_only: bool = False,
    mode: str = MODE_EVIDENCE_REVIEW,
    model_id: str = DEFAULT_FREE_MODEL,
    allow_network: bool = False,
    discover_models: bool = False,
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
    max_requests: int = DEFAULT_PILOT_MAX_REQUESTS,
    max_retrieval_calls: int = DEFAULT_MAX_RETRIEVAL_CALLS,
    deterministic_first: bool = False,
    manual_reference_file: Optional[pathlib.Path | str] = None,
    refresh_cache: bool = False,
    run_id: Optional[str] = None,
    export: bool = True,
    export_dir: Optional[pathlib.Path | str] = None,
    secret_file: Optional[pathlib.Path | str] = None,
    allow_file_fallback: bool = False,
    http_transport: Any = None,
    retrieval_http_transport: Any = None,
    independent_retriever: Any = None,
) -> Dict[str, Any]:
    """Run offline preview (default) or explicitly opted-in free-only AI verification."""
    selected = [str(f).strip() for f in (file_ids or []) if str(f).strip()]
    if ids_file:
        selected.extend(_load_ids_file(ids_file))
    selected_clean = selected or None

    res = run_ai_verify_workflow(
        db,
        config,
        field=field,
        scope=scope,
        limit=limit,
        file_ids=selected_clean,
        missing_only=missing_only,
        conflicts_only=conflicts_only,
        mode=mode,
        model_id=model_id,
        allow_network=allow_network,
        discover_models=discover_models,
        max_output_tokens=max_output_tokens,
        max_requests=max_requests,
        max_retrieval_calls=max_retrieval_calls,
        deterministic_first=deterministic_first,
        manual_reference_file=manual_reference_file,
        refresh_cache=refresh_cache,
        run_id=run_id,
        export=export,
        export_dir=export_dir,
        secret_file=secret_file,
        allow_file_fallback=allow_file_fallback,
        http_transport=http_transport,
        retrieval_http_transport=retrieval_http_transport,
        independent_retriever=independent_retriever,
        app_version=__version__,
    )

    m = res["manifest"]
    sc = m.get("selection_counts") or {}
    b = m.get("budget") or {}
    rb = m.get("retrieval_budget") or {}
    vc = m.get("verdict_counts") or {}
    print("\n=== AI KEY VERIFICATION SUMMARY (READ-ONLY) ===")
    print(
        f"  Run ID:           {m['run_id']}  |  Mode: {m['mode']}  |  "
        f"Network: {'FREE-ONLY LIVE' if m['allow_network'] else 'OFFLINE PREVIEW (0 calls)'}"
    )
    print(f"  Model:            {m['model_requested']}  |  Mutations: 0  |  Durable writes: 0")
    print(
        f"  Pool / Selected:  missing_key={sc.get('missing_key_pool', 0)}  "
        f"conflict_key={sc.get('conflict_key_pool', 0)}  "
        f"selected={sc.get('selected_total', 0)}  held={sc.get('held_total', 0)}  "
        f"processed={m.get('items_processed', 0)}"
    )
    print(
        f"  AI Budget/Cache:  cache_hits={m.get('cache_hits', 0)}  "
        f"est_calls={m.get('estimated_network_calls_before_run', 0)}  "
        f"attempts={b.get('attempts_reserved', 0)} (http_ok={b.get('http_success_count', 0)}, "
        f"valid_json={b.get('validated_json_success_count', 0)}, 429={b.get('attempts_429', 0)}, "
        f"fail={b.get('attempts_failed', 0)}, unk={b.get('attempts_unknown', 0)})  "
        f"cost=${b.get('actual_cost_usd', 0.0):.6f} (cost_unk={b.get('unknown_cost_count', 0)})"
    )
    print(
        f"  Retrieval Budget: calls={rb.get('calls_used', 0)}/{rb.get('max_calls', 0)}  "
        f"cache_hits={rb.get('cache_hits', 0)}  matches={rb.get('matches_returned', 0)}"
    )
    print(f"  Verdicts:         {vc}")
    if m.get("stop_reason"):
        print(f"  Stop reason:      {m['stop_reason']} (remaining={m.get('remaining_ids_count', 0)})")
    exp = res.get("exported_files") or {}
    if exp.get("run_dir"):
        print(f"  Export directory: {exp['run_dir']}")
        print(f"  Manifest digest:  {m.get('manifest_sha256', '')}")
    return res
