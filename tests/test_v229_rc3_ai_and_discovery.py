"""MusicVault v2.2.9 RC3 tests — Priority A (Mode B Independent Discovery) & Priority B (AI Reliability).

All tests run 100% offline with mocked HTTP transports, isolated temporary config/databases,
zero paid calls, zero live inference, zero real credentials, and zero production mutations.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from unittest.mock import patch

import pytest

from musicvault import __main__ as cli_main
from musicvault.cli.ai_verify import run_ai_status, run_ai_verify
from musicvault.config import Config
from musicvault.core.ai_key_evidence import (
    MODE_EVIDENCE_REVIEW,
    MODE_INDEPENDENT_DISCOVERY,
    VERDICT_ABSTAINED,
    VERDICT_CONFLICT_FLAGGED,
    VERDICT_REJECTED_VALIDATION,
    VERDICT_SUPPORTED_EXISTING_REVIEW,
    VERDICT_SUPPORTED_NEW_INDEPENDENT,
    VERDICT_TECHNICAL_FAILURE,
    build_track_evidence_bundle,
    validate_ai_proposal,
)
from musicvault.core.ai_key_workflow import run_ai_verify_workflow
from musicvault.core.ai_retrieval import (
    RetrievalBudget,
    RetrievalEvidenceCache,
    bounded_http_get,
    build_permitted_retriever,
    inspect_retrieval_routes,
    load_manual_reference_evidence,
)
from musicvault.core.live_progress import operation as progress_op
from musicvault.core.openrouter_adapter import (
    CONSERVATIVE_UNKNOWN_QUOTA_CAP,
    DEFAULT_FREE_MODEL,
    MAX_OUTPUT_TOKENS_CAP,
    OpenRouterClient,
    OpenRouterLedger,
    PaidModelBlockedError,
    QuotaBudget,
    build_sanitized_outbound_payload,
    parse_free_models_catalogue,
    parse_openrouter_key_quota,
    resolve_openrouter_credential,
)
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata


def _make_env(tmp_path: pathlib.Path) -> Tuple[Config, Database]:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg = Config(config_dir=cfg_dir)
    cfg.set("DRY_RUN", "True")
    cfg.set("SOURCE_FOLDER_ID", "SRC_RC3_ROOT_001")
    cfg.set("VAULT_FOLDER_ID", "VLT_RC3_ROOT_001")
    cfg.set("SHEET_ID", "SHEET_RC3_TEST_001")
    cfg.set("TERMS_CLEARED_PROVIDERS", "discogs,hdrr,getsongbpm")
    cfg.set("DISABLED_RESEARCH_PROVIDERS", "sonovault")
    db = Database(cfg.db_path)
    return cfg, db


def _add_track(
    db: Database,
    *,
    file_id: str,
    artist: str,
    title: str,
    role: str = "source",
    isrc: str = "",
    duration: float = 210.0,
    embedded_key: Optional[str] = None,
    embedded_bpm: Optional[float] = None,
    embedded_genre: Optional[str] = None,
    candidates: Sequence[Candidate] = (),
) -> Track:
    t = Track(
        file_id=file_id,
        name=f"{artist} - {title}.mp3",
        size=8_500_000,
        md5=f"md5_{file_id}",
        modified_time="2026-12-12T00:00:00Z",
        parent_id="PARENT_RC3",
        metadata=TrackMetadata(
            version="v1",
            artist=artist,
            title=title,
            duration=duration,
            isrc=isrc,
            embedded_key=embedded_key,
            embedded_bpm=embedded_bpm,
            embedded_genre=embedded_genre,
        ),
        is_live_source=(role == "source"),
    )
    db.save_track(t)
    with db._get_connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO root_membership (role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
            "VALUES (?, ?, ?, ?, ?, 'scan_rc3', 0)",
            (role, "SRC_RC3_ROOT_001" if role == "source" else "VLT_RC3_ROOT_001", file_id, "PARENT_RC3", '["Hardstyle"]'),
        )
        conn.commit()
    if candidates:
        for c in candidates:
            c.content_version = c.content_version or "v1"
        db.save_candidates(file_id, list(candidates), content_version="v1")
    return t


def _valid_ai_response(corr_id: str, field: str, decision: str, value: str, cited: List[str]) -> Dict[str, Any]:
    return {
        "correlation_id": corr_id,
        "field": field,
        "decision": decision,
        "proposed_value": value,
        "cited_evidence_ids": cited,
        "evidence_basis": "direct_recording" if cited else "insufficient",
        "version_uncertainty": False,
        "conflict_detected": decision == "conflict",
        "reasoning": f"Verified {value}" if value else "Insufficient evidence",
        "unverified_search_leads": [],
        "diagnostic_self_confidence": "HIGH" if value else "UNKNOWN",
    }


# ---------------------------------------------------------------------------
# Priority B.1: Unified credential resolution across ai-status and ai-verify
# ---------------------------------------------------------------------------

def test_unified_credential_resolution_default_home_file_and_safety(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ai-status --allow-key-file AND ai-verify --allow-key-file both locate ~/.openrouter_key identically."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    key_file = fake_home / ".openrouter_key"
    secret = "sk-or-v1-rc3unifiedsecret99999999"
    key_file.write_text(secret + "\n", encoding="utf-8")
    os.chmod(key_file, 0o600)

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY_FILE", raising=False)

    # Without allow_file_fallback -> missing
    raw0, diag0 = resolve_openrouter_credential(env={})
    assert raw0 == "" and diag0["key_present"] is False

    # With allow_file_fallback=True and secret_file=None -> resolves ~/.openrouter_key!
    raw1, diag1 = resolve_openrouter_credential(env={}, allow_file_fallback=True)
    assert raw1 == secret
    assert diag1["key_present"] is True
    assert diag1["source"] == "file:validated_0600"
    assert secret not in json.dumps(diag1)

    # Explicit env var wins over file
    env_sec = "sk-or-v1-envoverride8888888888"
    raw_env, diag_env = resolve_openrouter_credential(
        env={"OPENROUTER_API_KEY": env_sec}, allow_file_fallback=True
    )
    assert raw_env == env_sec and diag_env["source"] == "env:OPENROUTER_API_KEY"

    # Both ai-status and ai-verify CLI dispatch find the exact same ~/.openrouter_key!
    cfg, db = _make_env(tmp_path)
    _add_track(db, file_id="FILE_CRED_001", artist="Coone", title="Dum", embedded_key="1A")
    exp = tmp_path / "exp"
    monkeypatch.setenv("MUSICVAULT_CONFIG_DIR", str(cfg.config_dir))
    monkeypatch.setenv("MUSICVAULT_DEFAULT_EXPORT_DIR", str(exp))

    st = run_ai_status(cfg, allow_file_fallback=True, export_dir=exp)
    assert st["credential_diagnostics"]["key_present"] is True
    assert st["credential_diagnostics"]["source"] == "file:validated_0600"
    assert secret not in json.dumps(st)

    res = run_ai_verify(cfg, db, field="key", file_ids=["FILE_CRED_001"], allow_file_fallback=True, export_dir=exp)
    assert res["manifest"]["credential_diagnostics"]["key_present"] is True
    assert res["manifest"]["credential_diagnostics"]["source"] == "file:validated_0600"
    assert secret not in json.dumps(res)

    # Insecure permissions (0644) and symlinks are refused
    os.chmod(key_file, 0o644)
    raw_bad, diag_bad = resolve_openrouter_credential(env={}, allow_file_fallback=True)
    assert raw_bad == "" and diag_bad["key_present"] is False
    assert "insecure_secret_file_permissions" in diag_bad["error"]

    good_target = fake_home / "real_key"
    good_target.write_text(secret + "\n", encoding="utf-8")
    os.chmod(good_target, 0o600)
    key_file.unlink()
    key_file.symlink_to(good_target)
    raw_sym, diag_sym = resolve_openrouter_credential(env={}, allow_file_fallback=True)
    assert raw_sym == "" and diag_sym["key_present"] is False
    assert "symlink" in diag_sym["error"]


# ---------------------------------------------------------------------------
# Priority B.2: Stage C observed GET /api/v1/key nested quota & fail-closed
# ---------------------------------------------------------------------------

def test_observed_stage_c_nested_quota_and_fail_closed_edge_cases() -> None:
    """Reproduces exact Stage C GET /api/v1/key shape plus zero/scalar/bool/negative/malformed fail-closed."""
    # Exact observed Stage C shape
    observed = {
        "data": {
            "is_free_tier": True,
            "free_model_daily_requests": {"used": 0, "limit": 50, "remaining": 50},
            "rate_limit": {"requests": -1, "interval": "10s", "note": "deprecated"},
            "limit": 50.0,
            "usage": 0.0,
        }
    }
    q = parse_openrouter_key_quota(observed)
    assert q["ok"] is True
    assert q["is_free_tier"] is True
    assert q["daily_request_limit"] == 50
    assert q["daily_requests_used"] == 0
    assert q["daily_requests_remaining"] == 50
    assert q["quota_known"] is True
    assert q["consumes_inference_allowance"] is False

    # Valid zero remaining must NOT be dropped or treated as falsy!
    q_zero = parse_openrouter_key_quota(
        {"data": {"is_free_tier": True, "free_model_daily_requests": {"used": 50, "limit": 50, "remaining": 0}}}
    )
    assert q_zero["ok"] is True
    assert q_zero["daily_requests_remaining"] == 0
    assert q_zero["daily_request_limit"] == 50

    # Legacy scalar compatibility
    q_scalar = parse_openrouter_key_quota(
        {"data": {"is_free_tier": True, "free_model_daily_requests": 50, "free_model_daily_requests_remaining": 42}}
    )
    assert q_scalar["ok"] is True
    assert q_scalar["daily_request_limit"] == 50
    assert q_scalar["daily_requests_remaining"] == 42

    # Monetary credit limit ($50) with NO request quota fields -> never invent 50 requests!
    q_money_only = parse_openrouter_key_quota({"data": {"is_free_tier": True, "limit": 50.0, "usage": 1.25}})
    assert q_money_only["ok"] is True
    assert q_money_only["daily_request_limit"] is None
    assert q_money_only["daily_requests_remaining"] is None
    assert q_money_only["quota_known"] is False
    assert q_money_only["quota_policy"] == "unreported_conservative_cap"
    assert q_money_only["conservative_cap_if_unknown"] == CONSERVATIVE_UNKNOWN_QUOTA_CAP

    # Malformed fields MUST fail closed
    for bad in (
        "not_a_dict",
        {"data": "not_a_dict"},
        {"data": {"is_free_tier": "yes"}},
        {"data": {"free_model_daily_requests": True}},  # bool rejected!
        {"data": {"free_model_daily_requests": -5}},
        {"data": {"free_model_daily_requests": {"used": -1, "limit": 50, "remaining": 50}}},
        {"data": {"free_model_daily_requests": {"used": 0, "limit": True, "remaining": 50}}},
        {"data": {"free_model_daily_requests": {}}},
        {"data": {"free_model_daily_requests": "fifty"}},
    ):
        res = parse_openrouter_key_quota(bad)
        assert res["ok"] is False, f"Expected fail-closed for {bad!r}"


# ---------------------------------------------------------------------------
# Priority B.3: Live /api/v1/models discovery, zero-cost & structured filter
# ---------------------------------------------------------------------------

def test_live_catalogue_discovery_filters_zero_cost_structured_free_only(tmp_path: pathlib.Path) -> None:
    """Only explicit :free models with zero pricing across ALL keys + structured_outputs + response_format pass."""
    mock_models_payload = {
        "data": [
            {
                "id": "meta/muse-ember-1.1:free",
                "name": "Meta Muse Ember 1.1 (free)",
                "pricing": {"prompt": "0", "completion": "0", "request": "0", "image": "0"},
                "supported_parameters": ["structured_outputs", "response_format", "reasoning", "max_tokens"],
                "context_length": 32768,
                "top_provider": {"max_completion_tokens": 4096},
            },
            {
                "id": "liquid/lfm-3-1.7b:free",
                "name": "Liquid LFM 3 1.7B (free)",
                "pricing": {"prompt": "0", "completion": "0"},
                "supported_parameters": ["structured_outputs", "response_format"],
                "context_length": 32768,
                "top_provider": {"max_completion_tokens": 2048},
            },
            {
                "id": "qwen/no-structured:free",
                "name": "Qwen No Structured (free)",
                "pricing": {"prompt": "0", "completion": "0"},
                "supported_parameters": ["temperature"],  # Missing structured_outputs!
            },
            {
                "id": "sneaky/hidden-fee:free",
                "name": "Sneaky Fee Model",
                "pricing": {"prompt": "0", "completion": "0", "web_search": "0.01"},  # Positive fee!
                "supported_parameters": ["structured_outputs", "response_format"],
            },
            {
                "id": "openai/gpt-4o",
                "name": "Paid GPT-4o",
                "pricing": {"prompt": "0.005", "completion": "0.015"},
                "supported_parameters": ["structured_outputs", "response_format"],
            },
        ]
    }
    parsed = parse_free_models_catalogue(mock_models_payload)
    assert parsed["ok"] is True
    assert parsed["free_models_seen"] == 4
    v_ids = [m["model_id"] for m in parsed["verified_models"]]
    assert v_ids == ["meta/muse-ember-1.1:free", "liquid/lfm-3-1.7b:free"]
    assert parsed["verified_by_id"]["meta/muse-ember-1.1:free"]["supports_reasoning"] is True
    assert len(parsed["rejected_free_models"]) == 2

    # Cache round-trip via OpenRouterClient.discover_free_models
    calls = {"n": 0}

    def transport(method, url, headers, body, timeout):
        calls["n"] += 1
        return 200, {}, json.dumps(mock_models_payload).encode()

    ledger = OpenRouterLedger(tmp_path / "ledger")
    client = OpenRouterClient(api_key="sk-or-v1-testcat000001", http_transport=transport)
    c1 = client.discover_free_models(ledger=ledger)
    c2 = client.discover_free_models(ledger=ledger)
    assert c1["ok"] is True and c1["from_cache"] is False
    assert c2["ok"] is True and c2["from_cache"] is True
    assert calls["n"] == 1  # cached!


# ---------------------------------------------------------------------------
# Priority B.4: Stage C Meta Muse length truncation -> adaptive 4096 success,
#               404 unavailable, refusal, schema invalid, exit code & progress
# ---------------------------------------------------------------------------

def test_stage_c_reasoning_length_escalation_404_refusal_progress_and_exit_code(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reproduces Stage C Meta Muse 700-token reasoning empty content -> 4096 valid JSON, 404, refusal, progress & exit codes."""
    cfg, db = _make_env(tmp_path)
    fid = "FILE_STAGE_C_META_01"
    _add_track(db, file_id=fid, artist="Frontliner & John Harris", title="Loud (Radio Edit)", embedded_key="12B")

    # 1. Adaptive escalation from 700 -> 4096 on finish_reason=length empty content
    seen_max_tokens: List[int] = []
    seen_require_params: List[bool] = []

    def transport_muse(method, url, headers, body, timeout):
        if url.endswith("/models"):
            return 200, {}, json.dumps(
                {
                    "data": [
                        {
                            "id": "meta/muse-ember-1.1:free",
                            "pricing": {"prompt": "0", "completion": "0"},
                            "supported_parameters": ["structured_outputs", "response_format", "reasoning"],
                            "top_provider": {"max_completion_tokens": 4096},
                        }
                    ]
                }
            ).encode()
        if url.endswith("/key"):
            return 200, {}, json.dumps(
                {"data": {"is_free_tier": True, "free_model_daily_requests": {"used": 7, "limit": 50, "remaining": 43}}}
            ).encode()
        req = json.loads(body.decode("utf-8"))
        seen_max_tokens.append(req["max_tokens"])
        seen_require_params.append(bool((req.get("provider") or {}).get("require_parameters")))
        user_payload = json.loads(req["messages"][1]["content"])
        corr_id = user_payload["correlation_id"]
        ev_id = user_payload["evidence_items"][0]["evidence_id"]
        if req["max_tokens"] < MAX_OUTPUT_TOKENS_CAP:
            # Stage C exact failure: finish_reason=length, empty content, 698 reasoning tokens
            return 200, {}, json.dumps(
                {
                    "model": "meta/muse-ember-1.1:free",
                    "provider": "Meta",
                    "usage": {
                        "prompt_tokens": 220,
                        "completion_tokens": 720,
                        "completion_tokens_details": {"reasoning_tokens": 698},
                        "total_tokens": 940,
                        "cost": 0.0,
                    },
                    "choices": [{"finish_reason": "length", "message": {"role": "assistant", "content": ""}}],
                }
            ).encode()
        # Second attempt with 4096 succeeds!
        return 200, {}, json.dumps(
            {
                "model": "meta/muse-ember-1.1:free",
                "provider": "Meta",
                "usage": {
                    "prompt_tokens": 220,
                    "completion_tokens": 1055,
                    "completion_tokens_details": {"reasoning_tokens": 913},
                    "total_tokens": 1275,
                    "cost": 0.0,
                },
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(_valid_ai_response(corr_id, "key", "propose", "12B", [ev_id])),
                        },
                    }
                ],
            }
        ).encode()

    with progress_op(config=cfg, label="test_ai_verify", enabled=False) as prog:
        res = run_ai_verify_workflow(
            db,
            cfg,
            field="key",
            file_ids=[fid],
            model_id="meta/muse-ember-1.1:free",
            discover_models=True,
            max_output_tokens=700,
            allow_network=True,
            export=False,
            ledger_dir=tmp_path / "led_muse",
            env={"OPENROUTER_API_KEY": "sk-or-v1-mockmuse00001"},
            http_transport=transport_muse,
            sleep_fn=lambda _: None,
        )

    assert seen_max_tokens == [700, 4096]
    assert all(seen_require_params)
    assert res["manifest"]["hard_failure"] is False
    assert res["manifest"]["budget"]["http_success_count"] == 2
    assert res["manifest"]["budget"]["validated_json_success_count"] == 1
    assert res["manifest"]["budget"]["attempts_failed"] == 1
    assert res["manifest"]["budget"]["attempts_succeeded"] == 1
    assert res["results"][0]["verdict"] == VERDICT_SUPPORTED_EXISTING_REVIEW
    assert res["results"][0]["reasoning_tokens"] == 913
    assert res["results"][0]["finish_reason"] == "stop"
    assert res["results"][0]["cost_unknown"] is False
    # Live progress MUST have advanced to 1 processed (NOT 0 processed!)
    assert prog.processed == 1

    # 2. HTTP 404 model unavailable -> distinct classification, cost_unknown parity, hard_failure=True!
    def transport_404(method, url, headers, body, timeout):
        if url.endswith("/key"):
            return 200, {}, json.dumps(
                {"data": {"is_free_tier": True, "free_model_daily_requests": {"used": 0, "limit": 50, "remaining": 50}}}
            ).encode()
        if url.endswith("/models"):
            return 200, {}, json.dumps({"data": []}).encode()
        return 404, {}, json.dumps({"error": {"message": "No endpoints found that can handle the requested parameters."}}).encode()

    res_404 = run_ai_verify_workflow(
        db,
        cfg,
        field="key",
        file_ids=[fid],
        allow_network=True,
        export=False,
        ledger_dir=tmp_path / "led_404",
        env={"OPENROUTER_API_KEY": "sk-or-v1-mock40400001"},
        http_transport=transport_404,
    )
    assert res_404["results"][0]["verdict"] == VERDICT_TECHNICAL_FAILURE
    assert "http_404_model_or_endpoint_unavailable" in res_404["results"][0]["flags"]
    assert res_404["results"][0]["cost_unknown"] is True
    assert res_404["manifest"]["per_item_unknown_cost_rows"] == 1
    assert res_404["manifest"]["budget"]["unknown_cost_count"] == 1
    assert res_404["manifest"]["hard_failure"] is True

    # 3. CLI exit code is non-zero (1) on hard failure (missing API key with --allow-network)!
    exp_dir = tmp_path / "cli_fail_exp"
    monkeypatch.setenv("MUSICVAULT_CONFIG_DIR", str(cfg.config_dir))
    monkeypatch.setenv("MUSICVAULT_DEFAULT_EXPORT_DIR", str(exp_dir))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY_FILE", raising=False)
    rc_fail = cli_main.main(
        ["ai-verify", "--field", "key", "--file-id", fid, "--allow-network", "--export-dir", str(exp_dir)]
    )
    assert rc_fail == 1


# ---------------------------------------------------------------------------
# Priority A: Real Mode B retrieval wired into CLI, SSRF, key isolation,
#             Loud 12A vs 12B uncited conflict, same-lineage & zero-evidence skip
# ---------------------------------------------------------------------------

def test_mode_b_real_cli_dispatch_getsongbpm_and_key_isolation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real Mode B retrieval executes via CLI path with GetSongBPM CC BY 4.0, exact matching & API key isolation."""
    cfg, db = _make_env(tmp_path)
    gs_secret = "GETSONGBPM_SUPER_SECRET_KEY_777"
    cfg.set("GETSONGBPM_API_KEY", gs_secret)
    fid = "FILE_COONE_DUM_001"
    _add_track(db, file_id=fid, artist="Coone", title="Dum", duration=241.0)

    openrouter_seen_bodies: List[str] = []

    def mock_retrieval_http(method, url, headers, body, timeout):
        assert "api.getsong.co" in url
        return 200, {}, json.dumps(
            {
                "search": [
                    {
                        "title": "Dum (Wrong Remix)",
                        "artist": {"name": "Coone"},
                        "tempo": "155",
                        "open_key": "5m",
                        "duration": 241,
                    },
                    {
                        "title": "Dum",
                        "artist": {"name": "Coone"},
                        "tempo": "155",
                        "open_key": "1A",
                        "duration": 242,  # within ±4s tolerance!
                        "url": "https://api.getsong.co/song/coone-dum",
                    },
                ]
            }
        ).encode()

    def mock_openrouter_http(method, url, headers, body, timeout):
        if url.endswith("/key"):
            return 200, {}, json.dumps(
                {"data": {"is_free_tier": True, "free_model_daily_requests": {"used": 0, "limit": 50, "remaining": 50}}}
            ).encode()
        body_str = body.decode("utf-8")
        openrouter_seen_bodies.append(body_str)
        # Provider API key MUST NEVER leave its own provider or reach OpenRouter!
        assert gs_secret not in body_str
        req = json.loads(body_str)
        user_p = json.loads(req["messages"][1]["content"])
        corr_id = user_p["correlation_id"]
        ev_id = user_p["evidence_items"][0]["evidence_id"]
        return 200, {}, json.dumps(
            {
                "model": DEFAULT_FREE_MODEL,
                "provider": "mock",
                "usage": {"prompt_tokens": 100, "completion_tokens": 80, "total_tokens": 180, "cost": 0.0},
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(_valid_ai_response(corr_id, "key", "propose", "1A", [ev_id])),
                        },
                    }
                ],
            }
        ).encode()

    # Patch the transport functions at module level to test REAL CLI dispatch (no DI shortcut!)
    exp_dir = tmp_path / "mode_b_exp"
    monkeypatch.setenv("MUSICVAULT_CONFIG_DIR", str(cfg.config_dir))
    monkeypatch.setenv("MUSICVAULT_DEFAULT_EXPORT_DIR", str(exp_dir))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-mockcli000001")

    with patch("musicvault.core.openrouter_adapter._default_http_transport", side_effect=mock_openrouter_http), patch(
        "musicvault.core.ai_retrieval.bounded_http_get",
        side_effect=lambda url, **kw: (
            *mock_retrieval_http("GET", url, kw.get("headers") or {}, None, 15.0),
            "",
        ),
    ):
        rc = cli_main.main(
            [
                "ai-verify",
                "--field",
                "key",
                "--file-id",
                fid,
                "--mode",
                "independent-discovery",
                "--allow-network",
                "--max-retrieval-calls",
                "5",
                "--export-dir",
                str(exp_dir),
            ]
        )

    assert rc == 0
    assert len(openrouter_seen_bodies) == 1
    run_dirs = [p for p in exp_dir.iterdir() if p.is_dir() and p.name.startswith("ai_key_recovery_ai_key_")]
    assert run_dirs
    manifest = json.loads((run_dirs[0] / "ai_verify_manifest.json").read_text())
    results = json.loads((run_dirs[0] / "ai_verify_results.json").read_text())["items"]
    assert manifest["retrieval_budget"]["calls_used"] == 1
    assert manifest["retrieval_budget"]["matches_returned"] == 1
    assert manifest["retrieval_budget"]["rejected_version_or_duration"] == 1  # Wrong Remix rejected!
    assert manifest["budget"]["attempts_reserved"] == 1
    assert results[0]["verdict"] == VERDICT_SUPPORTED_NEW_INDEPENDENT
    assert results[0]["proposed_value"] == "1A"
    assert results[0]["independent_corroboration"] is True
    assert results[0]["multi_lineage_corroborated"] is False  # 1 new lineage != multi-lineage corroboration!
    assert results[0]["cited_lineages"] == ["aggregator_bpm"]


def test_mode_b_blocked_when_no_permitted_route_and_ssrf_redirect_blocked(tmp_path: pathlib.Path) -> None:
    """When no permitted key route is configured, Mode B explains missing config; SSRF redirects fail closed."""
    cfg, db = _make_env(tmp_path)
    # Neither GETSONGBPM_API_KEY nor ACOUSTICBRAINZ_ENABLED is set
    fid = "FILE_NOROUTE_001"
    _add_track(db, file_id=fid, artist="Coone", title="Dum")

    res = run_ai_verify_workflow(
        db,
        cfg,
        field="key",
        file_ids=[fid],
        mode=MODE_INDEPENDENT_DISCOVERY,
        allow_network=True,
        export=False,
        ledger_dir=tmp_path / "led_noroute",
        env={"OPENROUTER_API_KEY": "sk-or-v1-mocknoroute001"},
        http_transport=lambda m, u, h, b, t: (
            200,
            {},
            json.dumps({"data": {"is_free_tier": True, "free_model_daily_requests": {"used": 0, "limit": 50, "remaining": 50}}}).encode(),
        ),
    )
    # Zero usable evidence after blocked retrieval -> skipped inference with 0 AI calls!
    assert res["manifest"]["retrieval_routes"]["has_permitted_route"] is False
    missing_provs = {r["provider"] for r in res["manifest"]["retrieval_routes"]["missing_or_blocked_routes"]}
    assert {"getsongbpm", "acousticbrainz", "beatport", "tunebat"} <= missing_provs
    assert res["results"][0]["independent_discovery_status"] == "blocked_no_free_retrieval_route"
    assert res["results"][0]["execution_source"] == "skipped_zero_usable_evidence"
    assert res["manifest"]["budget"]["attempts_reserved"] == 0

    # SSRF redirect guard blocks redirect to loopback or Beatport
    code, _, _, err_loop = bounded_http_get(
        "https://api.getsong.co/search/?type=song",
        http_transport=lambda m, u, h, b, t: (302, {"location": "http://127.0.0.1/secret"}, b""),
    )
    assert "redirect_blocked_ssrf" in err_loop
    code2, _, _, err_bp = bounded_http_get(
        "https://api.getsong.co/search/?type=song",
        http_transport=lambda m, u, h, b, t: (302, {"location": "https://beatport.com/track/1"}, b""),
    )
    assert "redirect_blocked_ssrf" in err_bp


def test_loud_radio_edit_12a_vs_12b_uncited_conflict_and_manual_reference_surface(tmp_path: pathlib.Path) -> None:
    """Frontliner & John Harris — Loud (Radio Edit): if both 12B and 12A eligible evidence exist,
    local validator MUST flag conflict even if the model omits the disagreeing 12A item!
    """
    cfg, db = _make_env(tmp_path)
    fid = "FILE_LOUD_RADIO_01"
    t = _add_track(
        db,
        file_id=fid,
        artist="Frontliner & John Harris",
        title="Loud (Radio Edit)",
        duration=205.0,
        embedded_key="12B",
        embedded_bpm=150.0,
    )

    # Supply user manual reference file (12A) — explicitly labelled user_supplied_manual_reference
    ref_file = tmp_path / "manual_refs.json"
    ref_file.write_text(
        json.dumps(
            [
                {
                    "file_id": fid,
                    "field": "key",
                    "value": "C# minor",  # 12A (relative minor of 12B E major — NOT equal!)
                    "source_label": "owner_tunebat_screenshot_candidate",
                    "title": "Loud (Radio Edit)",
                    "artist": "Frontliner & John Harris",
                }
            ]
        ),
        encoding="utf-8",
    )
    manual_refs = load_manual_reference_evidence(ref_file)
    assert manual_refs[fid][0]["evidence_origin"] == "user_supplied_manual_reference"
    assert manual_refs[fid][0]["independent_engine_retrieval"] is False

    bundle = build_track_evidence_bundle(
        track_obj=t,
        raw_candidates=[],
        acoustic_row=None,
        cleared_families={"musicbrainz", "getsongbpm"},
        disabled_families={"sonovault"},
        field="key",
        mode=MODE_EVIDENCE_REVIEW,
        manual_references=manual_refs[fid],
    )
    assert len(bundle["evidence_items"]) == 2
    emb_item = next(it for it in bundle["evidence_items"] if it["source_family"] == "embedded_tag")
    assert emb_item["key"] == "12B"

    # Model cherry-picks ONLY the embedded 12B item and omits the 12A item!
    val = validate_ai_proposal(
        ai_output=_valid_ai_response("corr_loud", "key", "propose", "12B", [emb_item["evidence_id"]]),
        correlation_id="corr_loud",
        field="key",
        track_obj=t,
        evidence_bundle=bundle,
        cleared_families={"musicbrainz", "getsongbpm"},
        disabled_families={"sonovault"},
        mode=MODE_EVIDENCE_REVIEW,
    )
    assert val["verdict"] == VERDICT_CONFLICT_FLAGGED
    assert "uncited_eligible_evidence_conflict" in val["flags"]
    assert "key_relation:relative_major_minor" in val["flags"]
    assert val["normalized_value"] == ""


def test_deterministic_first_resolves_clean_single_source_with_zero_ai_calls(tmp_path: pathlib.Path) -> None:
    """--deterministic-first handles clean single-source normalization locally for $0 and 0 AI calls."""
    cfg, db = _make_env(tmp_path)
    fid = "FILE_DET_001"
    _add_track(db, file_id=fid, artist="Coone", title="Dum", embedded_key="G# minor")

    chat_calls = {"n": 0}

    def transport(m, u, h, b, t):
        if u.endswith("/key"):
            return 200, {}, json.dumps(
                {"data": {"is_free_tier": True, "free_model_daily_requests": {"used": 0, "limit": 50, "remaining": 50}}}
            ).encode()
        chat_calls["n"] += 1
        return 500, {}, b"{}"

    res = run_ai_verify_workflow(
        db,
        cfg,
        field="key",
        file_ids=[fid],
        allow_network=True,
        deterministic_first=True,
        export=False,
        ledger_dir=tmp_path / "led_det",
        env={"OPENROUTER_API_KEY": "sk-or-v1-mockdet00001"},
        http_transport=transport,
    )
    assert chat_calls["n"] == 0
    assert res["manifest"]["budget"]["attempts_reserved"] == 0
    assert res["results"][0]["execution_source"] == "deterministic_local"
    assert res["results"][0]["proposed_value"] == "1A"
    assert res["results"][0]["verdict"] == VERDICT_SUPPORTED_EXISTING_REVIEW


def test_mode_b_acousticbrainz_cc0_retrieval_and_same_lineage_dedup(tmp_path: pathlib.Path) -> None:
    """AcousticBrainz CC0 resolves MBID via MusicBrainz -> key/BPM; same-lineage duplicates never double-count."""
    cfg, db = _make_env(tmp_path)
    cfg.set("ACOUSTICBRAINZ_ENABLED", "True")
    fid = "FILE_AB_SAVING_01"
    t = _add_track(
        db,
        file_id=fid,
        artist="Gareth Emery & Standerwick",
        title="Saving Light (Hixxy Remix)",
        duration=255.0,
    )

    def mock_http(method, url, headers, body, timeout):
        if "musicbrainz.org/ws/2/recording" in url:
            return 200, {}, json.dumps(
                {
                    "recordings": [
                        {
                            "id": "mbid-wrong-orig",
                            "title": "Saving Light",
                            "length": 255000,
                            "artist-credit": [{"artist": {"name": "Gareth Emery & Standerwick"}}],
                        },
                        {
                            "id": "mbid-hixxy-remix-9a",
                            "title": "Saving Light (Hixxy Remix)",
                            "length": 256000,
                            "artist-credit": [{"artist": {"name": "Gareth Emery & Standerwick"}}],
                        },
                    ]
                }
            ).encode()
        if "acousticbrainz.org/api/v1/mbid-hixxy-remix-9a/low-level" in url:
            return 200, {}, json.dumps({"tonal": {"key_key": "E", "key_scale": "minor"}, "rhythm": {"bpm": 170.0}}).encode()
        return 404, {}, b"{}"

    rb = RetrievalBudget(max_calls=10)
    ret, diag = build_permitted_retriever(
        cfg,
        field="key",
        cleared_families={"musicbrainz", "acousticbrainz"},
        disabled_families={"sonovault"},
        retrieval_budget=rb,
        cache=RetrievalEvidenceCache(tmp_path / "rcache"),
        http_transport=mock_http,
    )
    assert ret is not None and diag["has_permitted_route"] is True
    items = ret({"artist": "Gareth Emery & Standerwick", "title": "Saving Light (Hixxy Remix)", "duration_seconds": 255.0, "field": "key"})
    assert len(items) == 1
    assert items[0]["source_family"] == "acousticbrainz"
    assert items[0]["normalized_value"] == "9A"  # E minor == 9A!
    assert items[0]["mbid"] == "mbid-hixxy-remix-9a"
    assert rb.calls_used == 2  # 1 MB + 1 AB
    assert rb.rejected_version_or_duration == 1  # Original mix rejected!

    # Same-lineage deduplication: two GetSongBPM / aggregator_bpm records count as ONE lineage!
    same_lineage_bundle = {
        "evidence_items": [
            {
                "evidence_id": "ev_gs1",
                "source_family": "getsongbpm",
                "source_lineage": "aggregator_bpm",
                "evidence_origin": "independent_new_retrieval",
                "field": "key",
                "value": "11A",
                "key": "11A",
                "title": "Living Fast",
                "artists": ["Act of Rage"],
                "verification": "Exact artist/title/version match",
            },
            {
                "evidence_id": "ev_gs2",
                "source_family": "getsongbpm",
                "source_lineage": "aggregator_bpm",
                "evidence_origin": "cached_permitted",
                "field": "key",
                "value": "11A",
                "key": "11A",
                "title": "Living Fast",
                "artists": ["Act of Rage"],
                "verification": "Duration supported",
            },
        ]
    }
    t_aor = _add_track(db, file_id="FILE_AOR_LF_01", artist="Act of Rage", title="Living Fast")
    val_sl = validate_ai_proposal(
        ai_output=_valid_ai_response("corr_aor", "key", "propose", "11A", ["ev_gs1", "ev_gs2"]),
        correlation_id="corr_aor",
        field="key",
        track_obj=t_aor,
        evidence_bundle=same_lineage_bundle,
        cleared_families={"getsongbpm"},
        disabled_families={"sonovault"},
        mode=MODE_INDEPENDENT_DISCOVERY,
    )
    assert val_sl["verdict"] == VERDICT_SUPPORTED_NEW_INDEPENDENT
    assert val_sl["multi_lineage_corroborated"] is False
    assert val_sl["cited_lineages"] == ["aggregator_bpm"]
    assert "same_lineage_deduplicated" in val_sl["flags"]


def test_model_refusal_and_schema_validation_classified_separately(tmp_path: pathlib.Path) -> None:
    """Model refusal and invalid schema output are classified as distinct technical failures, not abstentions."""
    payload = build_sanitized_outbound_payload(correlation_id="corr_ref1", field="key", artist="Coone", title="Dum")
    ledger = OpenRouterLedger(tmp_path / "led_ref")

    # 1. Refusal
    c_ref = OpenRouterClient(
        api_key="sk-or-v1-mockref00001",
        http_transport=lambda m, u, h, b, t: (
            200,
            {},
            json.dumps(
                {
                    "model": DEFAULT_FREE_MODEL,
                    "usage": {"total_tokens": 30, "cost": 0.0},
                    "choices": [{"finish_reason": "stop", "message": {"content": "", "refusal": "Cannot comply"}}],
                }
            ).encode(),
        ),
    )
    b_ref = QuotaBudget(max_requests=5)
    r_ref = c_ref.infer_structured_verification(sanitized_payload=payload, budget=b_ref, ledger=ledger, strict_schema=True)
    assert r_ref["ok"] is False
    assert r_ref["outcome"] == "model_refusal"
    assert b_ref.http_success_count == 1
    assert b_ref.validated_json_success_count == 0

    # 2. Schema invalid (missing required keys)
    c_sch = OpenRouterClient(
        api_key="sk-or-v1-mocksch00001",
        http_transport=lambda m, u, h, b, t: (
            200,
            {},
            json.dumps(
                {
                    "model": DEFAULT_FREE_MODEL,
                    "usage": {"total_tokens": 40, "cost": 0.0},
                    "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"decision": "propose"})}}],
                }
            ).encode(),
        ),
    )
    b_sch = QuotaBudget(max_requests=5)
    r_sch = c_sch.infer_structured_verification(sanitized_payload=payload, budget=b_sch, ledger=ledger, strict_schema=True)
    assert r_sch["ok"] is False
    assert r_sch["outcome"] == "schema_validation_failed"
    assert b_sch.http_success_count == 1
    assert b_sch.validated_json_success_count == 0
