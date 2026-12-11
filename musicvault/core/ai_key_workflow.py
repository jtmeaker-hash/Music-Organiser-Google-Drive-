"""Offline-default AI Key Verification workflow, 25-track frozen pilot & metrics evaluator.

All operations are strictly read-only toward production SQLite, Google Sheets, and Google Drive:
- Zero automatic writes, zero automatic candidate insertions, zero Drive/Sheets calls.
- Default ``allow_network = False``: selects eligible candidates, inspects local cache hits,
  estimates request budget, and sends ZERO HTTP requests.
- Online mode (``allow_network = True``) requires explicit opt-in, enforces free-only model
  allowlist, checks account quota, caps requests (default <=25 including retries), paces
  conservatively (10/min, 1 worker), persists cache/ledger/checkpoints outside SQLite, and
  hard-stops on 401/403, budget exhaustion, or any positive cost.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import pathlib
import re
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ..db import Database
from .ai_key_evidence import (
    MODE_EVIDENCE_REVIEW,
    MODE_INDEPENDENT_DISCOVERY,
    VERDICT_ABSTAINED,
    VERDICT_CONFLICT_FLAGGED,
    VERDICT_REJECTED_VALIDATION,
    VERDICT_SUPPORTED_EXISTING_REVIEW,
    VERDICT_SUPPORTED_NEW_INDEPENDENT,
    build_track_evidence_bundle,
    select_ai_verify_candidates,
    validate_ai_proposal,
)
from .camelot import canonical_camelot
from .coverage import _disabled_families
from .exports import resolve_export_dir, write_export_pair
from .field_contract import load_field_authority, values_agree
from .library_authority import load_authority_records
from .licensing import resolve_cleared_families
from .openrouter_adapter import (
    ALLOWED_FREE_MODELS,
    DATA_POLICY_DISCLOSURE,
    DEFAULT_FREE_MODEL,
    DEFAULT_MAX_PER_MINUTE,
    DEFAULT_PILOT_MAX_REQUESTS,
    AuthStoppedError,
    OpenRouterClient,
    OpenRouterLedger,
    PaidModelBlockedError,
    QuotaBudget,
    QuotaExhaustedError,
    build_sanitized_outbound_payload,
    make_opaque_correlation_id,
    redact_openrouter_secret,
    resolve_openrouter_credential,
    validate_free_model,
)

AI_KEY_WORKFLOW_VERSION = "v2.2.9_ai_key_recovery"
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

# Known diagnostic track patterns from Section 7 (identifiers only — NEVER injected as ground truth!)
DIAGNOSTIC_TRACK_PATTERNS: Tuple[Tuple[str, str, str], ...] = (
    ("Coone - Dum", "coone", "dum"),
    ("Act of Rage - Living Fast", "act of rage", "living fast"),
    ("Saving Light (Hixxy Remix)", "gareth emery", "saving light"),
    ("Da Tweekaz - Escape", "da tweekaz", "escape"),
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_obj(payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _safe_csv_cell(value: Any) -> str:
    s = "" if value is None else str(value)
    if s and s[0] in _CSV_FORMULA_PREFIXES:
        return "'" + s
    return s


def _atomic_write_json(path: pathlib.Path, payload: Any) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def _atomic_write_csv(path: pathlib.Path, rows: Sequence[Mapping[str, Any]], fieldnames: Sequence[str]) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(fieldnames), extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: _safe_csv_cell(row.get(k, "")) for k in fieldnames})
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(buf.getvalue(), encoding="utf-8")
    tmp.replace(path)
    return path


def _unique_run_dir(export_root: pathlib.Path, run_id: str) -> pathlib.Path:
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(run_id or "").strip()) or "ai_run"
    base = export_root / f"ai_key_recovery_{safe_id}"
    if not base.exists():
        return base
    idx = 2
    while (export_root / f"ai_key_recovery_{safe_id}_r{idx:02d}").exists():
        idx += 1
    return export_root / f"ai_key_recovery_{safe_id}_r{idx:02d}"


def _as_readonly_db(db: Any) -> Any:
    """Ensure read-only SQLite mode so library calls never mutate the DB (e.g. default rule seeding)."""
    db_path = getattr(db, "db_path", None)
    if db_path and pathlib.Path(db_path).exists() and not getattr(db, "_read_only", False):
        return Database(pathlib.Path(db_path), initialize=False, read_only=True)
    return db


def run_ai_verify_workflow(
    db: Any,
    config: Any,
    *,
    field: str = "key",
    scope: str = "all",
    limit: int = DEFAULT_PILOT_MAX_REQUESTS,
    file_ids: Optional[Sequence[str]] = None,
    missing_only: bool = False,
    conflicts_only: bool = False,
    mode: str = MODE_EVIDENCE_REVIEW,
    model_id: str = DEFAULT_FREE_MODEL,
    allow_network: bool = False,
    allow_smoke_router: bool = True,
    max_requests: int = DEFAULT_PILOT_MAX_REQUESTS,
    max_per_minute: int = DEFAULT_MAX_PER_MINUTE,
    refresh_cache: bool = False,
    run_id: Optional[str] = None,
    export: bool = True,
    export_dir: Optional[pathlib.Path | str] = None,
    ledger_dir: Optional[pathlib.Path | str] = None,
    env: Optional[Mapping[str, str]] = None,
    secret_file: Optional[pathlib.Path | str] = None,
    allow_file_fallback: bool = False,
    http_transport: Optional[Callable[..., Any]] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
    independent_retriever: Optional[Callable[[Mapping[str, Any]], Sequence[Mapping[str, Any]]]] = None,
    app_version: str = "2.2.8.1",
) -> Dict[str, Any]:
    """Run offline preview (default) or bounded free-only online AI key verification.

    Strictly read-only toward production DB, Google Sheets, and Google Drive.
    """
    # Validate free-only model up front (raises PaidModelBlockedError even in offline mode!)
    model_info = validate_free_model(model_id, allow_smoke_router=allow_smoke_router)
    eff_mode = (
        MODE_INDEPENDENT_DISCOVERY
        if str(mode or "").strip().lower().replace("-", "_") == MODE_INDEPENDENT_DISCOVERY
        else MODE_EVIDENCE_REVIEW
    )
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    eff_run_id = str(run_id or f"ai_{field}_{stamp}")

    resolved_exp = resolve_export_dir(config=config, override=export_dir, create=bool(export))
    export_root = pathlib.Path(resolved_exp["path"])
    eff_ledger_dir = pathlib.Path(ledger_dir) if ledger_dir else (export_root / "ai_key_recovery_ledger")
    ledger = OpenRouterLedger(eff_ledger_dir)

    # Enforce SQLite engine-level read-only access (zero DB writes even if caller passed RW handle!)
    db = _as_readonly_db(db)

    # Load policy & read-only DB data (zero writes!)
    with closing(db._get_connection()) as lic_conn:
        cleared_families, licensing_audit = resolve_cleared_families(config, conn=lic_conn)
    disabled_families = set(_disabled_families(config))

    selection = select_ai_verify_candidates(
        db,
        config,
        field=field,
        scope=scope,
        limit=min(max(1, int(limit)), 100),
        file_ids=file_ids,
        missing_only=missing_only,
        conflicts_only=conflicts_only,
    )
    selected_items = list(selection["selected"])
    sel_fids = sorted({str(it["file_id"]) for it in selected_items})
    track_objs = {t.file_id: t for t in db.get_all_tracks(live_only=False)}
    candidates_map = db.get_candidates_map(sel_fids) if sel_fids else {}
    field_auth = load_field_authority(db, sel_fids, include_acoustic=True)
    acoustic_by_id = dict(field_auth.get("acoustic") or {})

    # Load existing checkpoint for safe resume (never blindly repeat completed or unknown outcomes!)
    prev_cp = ledger.load_checkpoint(eff_run_id) or {}
    completed_keys: Dict[str, Dict[str, Any]] = dict(prev_cp.get("completed_items") or {})
    unknown_keys: Dict[str, Dict[str, Any]] = dict(prev_cp.get("unknown_outcome_items") or {})

    # Credential check (never dumps raw key!)
    raw_key, cred_diag = resolve_openrouter_credential(
        env=env,
        secret_file=secret_file,
        allow_file_fallback=allow_file_fallback,
    )
    forbidden_tokens = [
        str(getattr(config, "sheet_id", "") or ""),
        str(getattr(config, "source_folder_id", "") or ""),
        str(getattr(config, "vault_folder_id", "") or ""),
        raw_key,
    ] + list(sel_fids)

    # Pre-build permitted evidence bundles & check cache hits (0 network!)
    prepared: List[Dict[str, Any]] = []
    cache_hits = 0
    estimated_network_calls = 0
    for item in selected_items:
        fid = str(item["file_id"])
        fname = str(item["field"])
        t_obj = track_objs.get(fid)
        ev_bundle = build_track_evidence_bundle(
            track_obj=t_obj,
            raw_candidates=candidates_map.get(fid, []),
            acoustic_row=acoustic_by_id.get(fid),
            cleared_families=cleared_families,
            disabled_families=disabled_families,
            field=fname,
            independent_retriever=independent_retriever if allow_network else None,
            mode=eff_mode,
        )
        ckey = OpenRouterLedger.compute_cache_key(
            correlation_id=item["correlation_id"],
            field=fname,
            evidence_hash=ev_bundle["evidence_hash"],
            model_id=model_info["model_id"],
            mode=eff_mode,
        )
        cached = None if refresh_cache else ledger.get_cached(ckey)
        if cached is not None:
            cache_hits += 1
        elif f"{fid}:{fname}" not in completed_keys and f"{fid}:{fname}" not in unknown_keys:
            estimated_network_calls += 1

        prepared.append(
            {
                "item": item,
                "track": t_obj,
                "evidence_bundle": ev_bundle,
                "cache_key": ckey,
                "cached_entry": cached,
            }
        )

    # Budget & quota initialization
    budget = QuotaBudget(
        max_requests=max(1, int(max_requests)),
        max_per_minute=max(1, int(max_per_minute)),
    )
    quota_check: Optional[Dict[str, Any]] = None
    client: Optional[OpenRouterClient] = None
    stop_reason = ""

    if allow_network:
        if not raw_key:
            stop_reason = "missing_openrouter_api_key"
            budget.stopped_reason = stop_reason
        else:
            client = OpenRouterClient(
                api_key=raw_key,
                model_id=model_info["model_id"],
                allow_smoke_router=allow_smoke_router,
                http_transport=http_transport,
                sleep_fn=sleep_fn,
            )
            quota_check = client.check_quota()
            budget.quota_checked_utc = str(quota_check.get("checked_utc") or _utc_now())
            if not quota_check.get("ok"):
                stop_reason = f"quota_check_failed:{quota_check.get('error') or 'unknown'}"
                budget.stopped_reason = stop_reason
            else:
                budget.is_free_tier = quota_check.get("is_free_tier")
                budget.server_limit = quota_check.get("daily_request_limit")
                budget.server_remaining = quota_check.get("daily_requests_remaining")
                if budget.server_remaining is not None and budget.server_remaining <= 0:
                    stop_reason = "account_daily_quota_exhausted"
                    budget.stopped_reason = stop_reason

    results: List[Dict[str, Any]] = []
    evidence_ledger_entries: List[Dict[str, Any]] = []
    remaining_ids: List[str] = []

    for idx, prep in enumerate(prepared):
        item = prep["item"]
        fid = str(item["file_id"])
        fname = str(item["field"])
        corr_id = str(item["correlation_id"])
        pair_key = f"{fid}:{fname}"
        ev_bundle = prep["evidence_bundle"]
        ckey = prep["cache_key"]
        cached = prep["cached_entry"]
        t_obj = prep["track"]

        evidence_ledger_entries.append(
            {
                "correlation_id": corr_id,
                "field": fname,
                "mode": eff_mode,
                "evidence_hash": ev_bundle["evidence_hash"],
                "independent_discovery_status": ev_bundle["independent_discovery_status"],
                "new_independent_items_count": ev_bundle["new_independent_items_count"],
                "evidence_items": ev_bundle["evidence_items"],
            }
        )

        # 1. Reuse checkpointed completed item
        if pair_key in completed_keys and not refresh_cache:
            entry = dict(completed_keys[pair_key])
            entry["execution_source"] = "checkpoint_resumed"
            results.append(entry)
            continue

        # 2. Do NOT blindly resubmit unknown-outcome items from a crashed run!
        if pair_key in unknown_keys and not refresh_cache:
            entry = dict(unknown_keys[pair_key])
            entry["execution_source"] = "checkpoint_unknown_outcome_held"
            results.append(entry)
            continue

        # 3. Reuse deterministic cache hit (0 network calls!)
        if cached is not None:
            val_res = validate_ai_proposal(
                ai_output=cached.get("ai_output") or {},
                correlation_id=corr_id,
                field=fname,
                track_obj=t_obj,
                evidence_bundle=ev_bundle,
                existing_value=str(item.get("existing_value") or ""),
                manual_locked=False,
                cleared_families=cleared_families,
                disabled_families=disabled_families,
                mode=eff_mode,
            )
            row = _build_result_row(
                item=item,
                ev_bundle=ev_bundle,
                validation=val_res,
                execution_source="cache_hit",
                model_actual=str(cached.get("model_actual") or model_info["model_id"]),
                cost_usd=0.0,
                cost_unknown=False,
            )
            results.append(row)
            completed_keys[pair_key] = row
            continue

        # 4. Offline preview default -> send ZERO requests!
        if not allow_network:
            row = {
                "file_id": fid,
                "correlation_id": corr_id,
                "field": fname,
                "role": item["role"],
                "artist": item["artist"],
                "title": item["title"],
                "current_value": item["existing_value"],
                "proposed_value": "",
                "verdict": "offline_preview_pending",
                "execution_source": "offline_preview",
                "independent_corroboration": False,
                "independent_discovery_status": ev_bundle["independent_discovery_status"],
                "evidence_items_count": len(ev_bundle["evidence_items"]),
                "cited_families": [],
                "ai_verified_durable": False,
                "auto_write_authorized": False,
                "flags": ["offline_no_network_sent"],
                "reasons": ["dry_run_offline_preview_only"],
            }
            results.append(row)
            remaining_ids.append(fid)
            continue

        # 5. Online bounded free-only inference
        if stop_reason or client is None:
            remaining_ids.append(fid)
            continue

        meta = getattr(t_obj, "metadata", None)
        outbound = build_sanitized_outbound_payload(
            correlation_id=corr_id,
            field=fname,
            artist=item["artist"],
            title=item["title"],
            version_hint=str(getattr(meta, "filename_remixer_hint", "") if meta else ""),
            isrc=str(getattr(meta, "isrc", "") if meta else ""),
            duration_seconds=getattr(meta, "duration", None) if meta else None,
            evidence_excerpts=ev_bundle["evidence_items"],
            forbidden_tokens=forbidden_tokens,
        )

        try:
            call_res = client.infer_structured_verification(
                sanitized_payload=outbound,
                budget=budget,
                ledger=ledger,
                forbidden_tokens=forbidden_tokens,
                mode=eff_mode,
            )
        except (AuthStoppedError, PaidModelBlockedError, QuotaExhaustedError) as exc:
            stop_reason = redact_openrouter_secret(str(exc), raw_key)[:200]
            budget.stopped_reason = stop_reason
            remaining_ids.extend(str(p["item"]["file_id"]) for p in prepared[idx:])
            break

        if not call_res.get("ok"):
            outcome = str(call_res.get("outcome") or "failed")
            row = {
                "file_id": fid,
                "correlation_id": corr_id,
                "field": fname,
                "role": item["role"],
                "artist": item["artist"],
                "title": item["title"],
                "current_value": item["existing_value"],
                "proposed_value": "",
                "verdict": VERDICT_ABSTAINED,
                "execution_source": f"network_{outcome}",
                "independent_corroboration": False,
                "independent_discovery_status": ev_bundle["independent_discovery_status"],
                "evidence_items_count": len(ev_bundle["evidence_items"]),
                "cited_families": [],
                "ai_verified_durable": False,
                "auto_write_authorized": False,
                "cost_usd": call_res.get("cost_usd"),
                "cost_unknown": bool(call_res.get("cost_unknown")),
                "flags": [outcome],
                "reasons": [str(call_res.get("error") or outcome)],
            }
            results.append(row)
            if outcome.startswith("unknown"):
                unknown_keys[pair_key] = row
            ledger.save_checkpoint(
                eff_run_id,
                {
                    "run_id": eff_run_id,
                    "completed_items": completed_keys,
                    "unknown_outcome_items": unknown_keys,
                    "remaining_ids": remaining_ids,
                    "stop_reason": stop_reason,
                    "budget": budget.to_dict(),
                },
            )
            continue

        ai_out = call_res["output"]
        val_res = validate_ai_proposal(
            ai_output=ai_out,
            correlation_id=corr_id,
            field=fname,
            track_obj=t_obj,
            evidence_bundle=ev_bundle,
            existing_value=str(item.get("existing_value") or ""),
            manual_locked=False,
            cleared_families=cleared_families,
            disabled_families=disabled_families,
            mode=eff_mode,
        )
        ledger.put_cached(
            ckey,
            {
                "cached_utc": _utc_now(),
                "correlation_id": corr_id,
                "field": fname,
                "model_requested": model_info["model_id"],
                "model_actual": call_res.get("model_actual") or model_info["model_id"],
                "provider_actual": call_res.get("provider_actual") or "",
                "mode": eff_mode,
                "evidence_hash": ev_bundle["evidence_hash"],
                "ai_output": ai_out,
            },
        )
        row = _build_result_row(
            item=item,
            ev_bundle=ev_bundle,
            validation=val_res,
            execution_source="live_inference",
            model_actual=str(call_res.get("model_actual") or model_info["model_id"]),
            cost_usd=call_res.get("cost_usd"),
            cost_unknown=bool(call_res.get("cost_unknown")),
        )
        results.append(row)
        completed_keys[pair_key] = row
        ledger.save_checkpoint(
            eff_run_id,
            {
                "run_id": eff_run_id,
                "completed_items": completed_keys,
                "unknown_outcome_items": unknown_keys,
                "remaining_ids": remaining_ids,
                "stop_reason": stop_reason,
                "budget": budget.to_dict(),
            },
        )

    # Final checkpoint save
    cp_path = ledger.save_checkpoint(
        eff_run_id,
        {
            "run_id": eff_run_id,
            "completed_items": completed_keys,
            "unknown_outcome_items": unknown_keys,
            "remaining_ids": remaining_ids,
            "stop_reason": stop_reason,
            "budget": budget.to_dict(),
        },
    )

    verdict_counts = Counter(str(r.get("verdict") or "") for r in results)
    source_counts = Counter(str(r.get("execution_source") or "") for r in results)

    manifest = {
        "version": AI_KEY_WORKFLOW_VERSION,
        "app_version": app_version,
        "run_id": eff_run_id,
        "generated_utc": _utc_now(),
        "read_only": True,
        "db_mutations": 0,
        "sheet_writes": 0,
        "drive_moves": 0,
        "durable_decisions_written": 0,
        "allow_network": bool(allow_network),
        "free_only_enforced": True,
        "paid_fallback_allowed": False,
        "paid_web_search_enabled": False,
        "mode": eff_mode,
        "model_requested": model_info["model_id"],
        "scope": selection["scope"],
        "field": field,
        "data_policy_disclosure": DATA_POLICY_DISCLOSURE,
        "credential_diagnostics": cred_diag,
        "quota_check": quota_check,
        "budget": budget.to_dict(),
        "selection_counts": selection["counts"],
        "duplicate_input_ids": selection["duplicate_input_ids"],
        "estimated_network_calls_before_run": estimated_network_calls,
        "cache_hits": cache_hits,
        "verdict_counts": dict(verdict_counts),
        "execution_source_counts": dict(source_counts),
        "remaining_ids_count": len(remaining_ids),
        "stop_reason": stop_reason,
        "checkpoint_path": str(cp_path),
        "ledger_dir": str(eff_ledger_dir),
    }
    manifest["manifest_sha256"] = _sha256_obj(manifest)

    exported_files: Dict[str, str] = {}
    if export:
        run_dir = _unique_run_dir(export_root, eff_run_id)
        run_dir.mkdir(parents=True, exist_ok=True)
        exported_files["manifest_json"] = str(_atomic_write_json(run_dir / "ai_verify_manifest.json", manifest))
        exported_files["results_json"] = str(_atomic_write_json(run_dir / "ai_verify_results.json", {"run_id": eff_run_id, "items": results}))
        exported_files["results_csv"] = str(
            _atomic_write_csv(
                run_dir / "ai_verify_results.csv",
                results,
                fieldnames=(
                    "file_id",
                    "correlation_id",
                    "field",
                    "role",
                    "artist",
                    "title",
                    "current_value",
                    "proposed_value",
                    "verdict",
                    "execution_source",
                    "independent_corroboration",
                    "independent_discovery_status",
                    "model_actual",
                    "cost_usd",
                    "cost_unknown",
                    "ai_self_confidence_diagnostic_only",
                    "cited_families",
                    "flags",
                    "reasons",
                ),
            )
        )
        exported_files["evidence_ledger_json"] = str(
            _atomic_write_json(run_dir / "ai_evidence_ledger.json", {"run_id": eff_run_id, "entries": evidence_ledger_entries})
        )
        exported_files["held_items_json"] = str(
            _atomic_write_json(run_dir / "ai_held_items.json", {"run_id": eff_run_id, "held": selection["held"]})
        )
        try:
            pair = write_export_pair(
                "ai_verify",
                manifest,
                version=app_version,
                rows=results[:500] if results else None,
                directory=export_root,
                config=config,
            )
            exported_files["export_manifest_entry_json"] = str(pair.get("json_path") or "")
        except Exception:  # noqa: BLE001
            pass
        exported_files["run_dir"] = str(run_dir)

    return {
        "manifest": manifest,
        "selection": selection,
        "results": results,
        "evidence_ledger": evidence_ledger_entries,
        "remaining_ids": remaining_ids,
        "exported_files": exported_files,
    }


def _build_result_row(
    *,
    item: Mapping[str, Any],
    ev_bundle: Mapping[str, Any],
    validation: Mapping[str, Any],
    execution_source: str,
    model_actual: str,
    cost_usd: Optional[float],
    cost_unknown: bool,
) -> Dict[str, Any]:
    return {
        "file_id": item["file_id"],
        "correlation_id": item["correlation_id"],
        "field": item["field"],
        "role": item["role"],
        "artist": item["artist"],
        "title": item["title"],
        "current_value": item["existing_value"],
        "proposed_value": validation.get("normalized_value") or "",
        "verdict": validation.get("verdict") or VERDICT_ABSTAINED,
        "execution_source": execution_source,
        "independent_corroboration": bool(validation.get("independent_corroboration")),
        "independent_discovery_status": ev_bundle.get("independent_discovery_status") or "",
        "evidence_items_count": len(ev_bundle.get("evidence_items") or []),
        "cited_evidence_ids": list(validation.get("cited_evidence_ids") or []),
        "cited_families": list(validation.get("cited_families") or []),
        "unverified_search_leads": list(validation.get("unverified_search_leads") or []),
        "model_actual": model_actual,
        "cost_usd": cost_usd,
        "cost_unknown": cost_unknown,
        "ai_self_confidence_diagnostic_only": validation.get("ai_self_confidence_diagnostic_only") or "UNKNOWN",
        "ai_verified_durable": False,
        "auto_write_authorized": False,
        "flags": list(validation.get("flags") or []),
        "reasons": list(validation.get("reasons") or []),
    }


def build_25_track_pilot_manifest(
    db: Any,
    config: Any,
    *,
    target_size: int = 25,
) -> Dict[str, Any]:
    """Build the frozen 25-track key-first pilot manifest separating diagnostic vs blind held-out sets.

    Locates the 4 named diagnostic tracks (``Coone - Dum``, ``Act of Rage - Living Fast``,
    ``Saving Light (Hixxy Remix)``, ``Da Tweekaz - Escape``) and stratifies the remaining slots
    across missing keys, conflicting keys, original/remix editions, populated controls, manual
    locks, unresolved identities, Source and Vault, and varied genres.
    NEVER injects external reference labels into prompts or candidate inputs!
    """
    db = _as_readonly_db(db)
    auth_bundle = load_authority_records(db, config, scope="all")
    auth_by_id = {str(t["file_id"]): t for t in (auth_bundle.get("tracks") or []) if t.get("file_id")}
    tracks = db.get_all_tracks(live_only=False)
    track_by_id = {t.file_id: t for t in tracks}

    diagnostic_entries: List[Dict[str, Any]] = []
    seen_ids: Set[str] = set()

    # 1. Locate exact file IDs for the 4 diagnostic cases (deterministic order)
    for label, art_sub, tit_sub in DIAGNOSTIC_TRACK_PATTERNS:
        matches = []
        for t in sorted(tracks, key=lambda x: x.file_id):
            a = str(getattr(t.metadata, "artist", "") or "").lower()
            ti = str(getattr(t.metadata, "title", "") or "").lower()
            nm = str(t.name or "").lower()
            if (not art_sub or art_sub in a or art_sub in nm) and (tit_sub in ti or tit_sub in nm):
                matches.append(t)
        for m in matches[:1]:  # 1 canonical representative per diagnostic label
            if m.file_id in seen_ids:
                continue
            seen_ids.add(m.file_id)
            rec = auth_by_id.get(m.file_id) or {}
            diagnostic_entries.append(
                {
                    "file_id": m.file_id,
                    "correlation_id": make_opaque_correlation_id(m.file_id),
                    "split": "diagnostic_development",
                    "stratum": f"diagnostic:{label}",
                    "artist": str(getattr(m.metadata, "artist", "") or ""),
                    "title": str(getattr(m.metadata, "title", "") or ""),
                    "version": str(getattr(m.metadata, "version", "") or ""),
                    "role": str((rec.get("membership") or {}).get("role") or "unknown"),
                    "baseline_key": str(((rec.get("fields") or {}).get("key") or {}).get("resolved_value") or ""),
                    "baseline_bpm": str(((rec.get("fields") or {}).get("bpm") or {}).get("resolved_value") or ""),
                    "baseline_genre": str(((rec.get("fields") or {}).get("genre") or {}).get("resolved_value") or ""),
                }
            )

    # 2. Stratify blind held-out set across remaining key-first buckets
    buckets: Dict[str, List[str]] = defaultdict(list)
    for fid in sorted(auth_by_id.keys()):
        if fid in seen_ids:
            continue
        rec = auth_by_id[fid]
        t = track_by_id.get(fid)
        if t is None:
            continue
        k_entry = (rec.get("fields") or {}).get("key") or {}
        g_entry = (rec.get("fields") or {}).get("genre") or {}
        role = str((rec.get("membership") or {}).get("role") or "unknown")
        ac = rec.get("acoustic") or {}
        meta = t.metadata
        ek = canonical_camelot(getattr(meta, "embedded_key", "") or "")
        ak = canonical_camelot(ac.get("key") or "")
        k_val = str(k_entry.get("resolved_value") or "").strip()
        title_low = str(getattr(meta, "title", "") or t.name or "").lower()

        if k_entry.get("manual_lock"):
            buckets["manual_lock"].append(fid)
        elif not rec.get("identity_verified"):
            buckets["unresolved_identity"].append(fid)
        elif ek and ak and ek != ak:
            buckets["conflicting_key"].append(fid)
        elif any(tok in title_low for tok in ("remix", "edit", "bootleg", "vip", "rework")):
            buckets["remix_or_edit"].append(fid)
        elif k_val:
            buckets["populated_key_control"].append(fid)
        elif not k_val and role == "source":
            buckets["missing_key_source"].append(fid)
        elif not k_val and role == "vault":
            buckets["missing_key_vault"].append(fid)
        if g_entry.get("resolved_value") and str(g_entry.get("resolved_value")) != "Hardstyle":
            buckets["varied_genre"].append(fid)

    ordered_strata = (
        "conflicting_key",
        "missing_key_source",
        "missing_key_vault",
        "remix_or_edit",
        "populated_key_control",
        "varied_genre",
        "manual_lock",
        "unresolved_identity",
    )
    held_out: List[Dict[str, Any]] = []
    cursors = {b: 0 for b in ordered_strata}
    total_target = max(len(diagnostic_entries), int(target_size))
    progressed = True
    while (len(diagnostic_entries) + len(held_out)) < total_target and progressed:
        progressed = False
        for b in ordered_strata:
            pool = buckets.get(b) or []
            while cursors[b] < len(pool) and pool[cursors[b]] in seen_ids:
                cursors[b] += 1
            if cursors[b] < len(pool):
                fid = pool[cursors[b]]
                cursors[b] += 1
                seen_ids.add(fid)
                rec = auth_by_id[fid]
                t = track_by_id[fid]
                held_out.append(
                    {
                        "file_id": fid,
                        "correlation_id": make_opaque_correlation_id(fid),
                        "split": "blind_held_out",
                        "stratum": b,
                        "artist": str(getattr(t.metadata, "artist", "") or ""),
                        "title": str(getattr(t.metadata, "title", "") or ""),
                        "version": str(getattr(t.metadata, "version", "") or ""),
                        "role": str((rec.get("membership") or {}).get("role") or "unknown"),
                        "baseline_key": str(((rec.get("fields") or {}).get("key") or {}).get("resolved_value") or ""),
                        "baseline_bpm": str(((rec.get("fields") or {}).get("bpm") or {}).get("resolved_value") or ""),
                        "baseline_genre": str(((rec.get("fields") or {}).get("genre") or {}).get("resolved_value") or ""),
                    }
                )
                progressed = True
                if (len(diagnostic_entries) + len(held_out)) >= total_target:
                    break

    all_entries = diagnostic_entries + held_out
    return {
        "version": AI_KEY_WORKFLOW_VERSION,
        "generated_utc": _utc_now(),
        "target_size": total_target,
        "selected_count": len(all_entries),
        "diagnostic_count": len(diagnostic_entries),
        "blind_held_out_count": len(held_out),
        "strata_counts": dict(Counter(e["stratum"] for e in all_entries)),
        "entries": all_entries,
        "pilot_manifest_sha256": _sha256_obj(all_entries),
        "note": "Reference labels are NEVER injected into model prompts or candidate inputs.",
    }


def evaluate_ai_pilot_metrics(
    *,
    results: Sequence[Mapping[str, Any]],
    ground_truth_labels: Optional[Sequence[Mapping[str, Any]]] = None,
    budget: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Evaluate exact Section 7 metrics and pilot release gate (ADVISORY unless proven safe)."""
    by_key = {(str(r.get("file_id") or ""), str(r.get("field") or "")): r for r in results}
    labels = list(ground_truth_labels or [])

    supported_verdicts = {VERDICT_SUPPORTED_NEW_INDEPENDENT, VERDICT_SUPPORTED_EXISTING_REVIEW}

    labelled_n = 0
    supported_eval = 0
    exact_correct = 0
    false_supported = 0
    wrong_recording_promoted = 0
    conflicts_detected = 0
    independent_new_recovered = 0
    abstained_n = sum(1 for r in results if r.get("verdict") == VERDICT_ABSTAINED)
    cache_hits = sum(1 for r in results if r.get("execution_source") == "cache_hit")
    mode_a_supported = sum(1 for r in results if r.get("verdict") == VERDICT_SUPPORTED_EXISTING_REVIEW)
    mode_b_supported = sum(1 for r in results if r.get("verdict") == VERDICT_SUPPORTED_NEW_INDEPENDENT)

    for lbl in labels:
        fid = str(lbl.get("file_id") or "")
        fld = str(lbl.get("field") or "key")
        exp = str(lbl.get("expected_value") or "").strip()
        rec = by_key.get((fid, fld))
        if rec is None or not exp:
            continue
        labelled_n += 1
        v = str(rec.get("verdict") or "")
        prop = str(rec.get("proposed_value") or "").strip()
        if v == VERDICT_CONFLICT_FLAGGED:
            conflicts_detected += 1
        if v in supported_verdicts:
            supported_eval += 1
            if v == VERDICT_SUPPORTED_NEW_INDEPENDENT:
                independent_new_recovered += 1
            if values_agree(fld, prop, exp):
                exact_correct += 1
            else:
                false_supported += 1
                if lbl.get("wrong_recording_trap"):
                    wrong_recording_promoted += 1

    precision = round(exact_correct / supported_eval, 4) if supported_eval > 0 else None
    false_rate = round(false_supported / supported_eval, 4) if supported_eval > 0 else (0.0 if labelled_n > 0 else None)
    coverage = round(supported_eval / labelled_n, 4) if labelled_n > 0 else None
    abstention_rate = round(abstained_n / len(results), 4) if results else None
    cache_reuse_rate = round(cache_hits / len(results), 4) if results else None

    attempts = int((budget or {}).get("attempts_reserved") or 0)
    actual_cost = float((budget or {}).get("actual_cost_usd") or 0.0)
    req_per_useful = round(attempts / exact_correct, 3) if exact_correct > 0 else None
    cost_per_useful = round(actual_cost / exact_correct, 6) if exact_correct > 0 else None

    gates = {
        "zero_false_supported_keys": false_supported == 0,
        "zero_wrong_recording_promotions": wrong_recording_promoted == 0,
        "zero_positive_cost": actual_cost == 0.0,
        "labelled_evaluation_provided": labelled_n > 0,
        "autonomous_writeback_authorized": False,  # NEVER authorized even at 25/25!
    }
    pilot_ready = (
        gates["zero_false_supported_keys"]
        and gates["zero_wrong_recording_promotions"]
        and gates["zero_positive_cost"]
        and gates["labelled_evaluation_provided"]
        and exact_correct > 0
    )

    return {
        "gate_status": "PILOT_PASS_READ_ONLY" if pilot_ready else "ADVISORY",
        "gates": gates,
        "total_results": len(results),
        "labelled_evaluated": labelled_n,
        "supported_proposals_evaluated": supported_eval,
        "exact_correct_supported": exact_correct,
        "false_supported_proposals": false_supported,
        "wrong_recording_promotions": wrong_recording_promoted,
        "conflicts_detected": conflicts_detected,
        "independent_new_evidence_recovered": independent_new_recovered,
        "mode_a_existing_evidence_supported": mode_a_supported,
        "mode_b_independent_retrieval_supported": mode_b_supported,
        "exact_accuracy_on_supported": precision,
        "false_correction_rate": false_rate,
        "labelled_coverage": coverage,
        "abstention_rate": abstention_rate,
        "cache_reuse_rate": cache_reuse_rate,
        "requests_attempted": attempts,
        "actual_cost_usd": actual_cost,
        "requests_per_useful_supported": req_per_useful,
        "cost_per_useful_supported_usd": cost_per_useful,
    }
