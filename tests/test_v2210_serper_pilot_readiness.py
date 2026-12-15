"""Offline Stage B refinement and pilot-readiness tests (v2.2.10).

100% offline: fake HTTP transports only, no live Serper/Google/Drive/Sheet call, no real key,
no paid credit. Uses authorized/sanitized synthetic fixtures only; never real result cache,
raw snippets or owner IDs.
"""
from __future__ import annotations

import hashlib
import io
import json
import pathlib
from contextlib import redirect_stdout
from typing import Any, Dict, List, Optional

import pytest

from musicvault import __main__ as cli_main
from musicvault.cli.serper import (
    run_serper_budget,
    run_serper_pilot_select,
    run_serper_research,
    run_serper_status,
    serper_research_exit_code,
)
from musicvault.core.catalogue_authority import origin_of, recording_identity, resolve_field
from musicvault.core.field_contract import HOLD_PROVIDER_TERMS, evaluate_change
from musicvault.core.licensing import (
    SERPER_DISCOVERED_FAMILIES,
    source_permissions_report,
    source_use_permissions,
)
from musicvault.core.serper_extract import (
    build_refinement_queries,
    canonical_identity,
    classify_source,
    extract_from_response,
)
from musicvault.core.serper_pilot import (
    export_pilot_selection,
    select_pilot_tracks,
    write_ids_file,
)
from musicvault.core.serper_workflow import (
    SerperBudgetStore,
    SerperLedger,
    _verify_export_files,
    run_serper_recovery_workflow,
    serper_candidates_for_track,
)
from musicvault.models import Candidate
from musicvault.providers.serper import DEFAULT_BATCH_SIZE

from tests.test_v2210_serper_metadata import (
    SECRET,
    FakeResponse,
    Transport,
    _add_track,
    _beatport_response,
    _make_env,
    _tunebat_response,
)

SNIPPET_MARKER = "RESTRICTED_SNIPPET_TEXT_XYZ"


def _seed_existing_bpm_candidate(db, file_id: str, artist: str, title: str, bpm: float) -> None:
    db.save_candidates(
        file_id,
        [
            Candidate(
                provider="MusicBrainz",
                source_family="musicbrainz",
                title=title,
                artists=[artist],
                bpm=bpm,
                verification="Exact title/artist match",
                match_confidence="exact",
                content_version="v1",
            )
        ],
        content_version="v1",
    )


# ---------------------------------------------------------------------------
# 1. Fail-closed source permissions, retention and minimization
# ---------------------------------------------------------------------------


def test_terms_gate_is_false_by_default_and_not_a_metadata_conflict(tmp_path: pathlib.Path) -> None:
    cfg, _db = _make_env(tmp_path, terms=False)
    assert cfg.serper_terms_cleared is False
    report = source_permissions_report(cfg)
    assert set(report) == set(SERPER_DISCOVERED_FAMILIES)
    for fam in SERPER_DISCOVERED_FAMILIES:
        dec = report[fam]["decisions"]
        assert dec["cache_raw_response"]["permitted"] is False
        assert dec["sheet_export"]["permitted"] is False
        assert dec["durable_db_write"]["permitted"] is False
        assert dec["lookup"]["status"] == "owner_decision_required"
    held = evaluate_change(
        "bpm",
        before="",
        after="170",
        level="MEDIUM",
        provenance=["tunebat"],
        proposal={"recording_identity_confidence": "MEDIUM"},
        provider_allowed=False,
    )
    assert held["outcome"] == "hold"
    assert held["code"] == HOLD_PROVIDER_TERMS
    assert held["code"] != "unresolved_metadata_conflict"


def test_live_transient_evaluation_stores_no_raw_cache_snippet_or_checkpoint(tmp_path: pathlib.Path) -> None:
    cfg, db = _make_env(tmp_path, terms=False)
    _add_track(db, file_id="FILE_TRANSIENT_1", artist="Da Tweekaz", title="Escape")
    exp = tmp_path / "exp_transient"

    def handler(q: str, _c: int) -> Dict[str, Any]:
        data = _tunebat_response(
            q, "Escape by Da Tweekaz - Tunebat", "Escape", f"{SNIPPET_MARKER} BPM: 150 | Key: 4A"
        )
        return data

    transport = Transport(handler)
    buf = io.StringIO()
    with redirect_stdout(buf):
        res = run_serper_recovery_workflow(
            db, cfg, fields="bpm-key", allow_network=True, export=True, export_dir=exp,
            run_id="transient_run", http_transport=transport, sleep_fn=lambda _s: None, refine=False,
        )
    # Transient evaluation still works in memory.
    result = res["results"][0]
    assert result["field_results"]["bpm"]["candidate_value"] == "150"
    assert result["field_results"]["key"]["candidate_value"] == "4A"
    # Terms-held reason is correctly labelled; counters separate evaluation from persistence.
    for fname in ("bpm", "key"):
        fr = result["field_results"][fname]
        assert fr["sheet_plan_eligible"] is False
        assert fr["sheet_hold_reason"] == HOLD_PROVIDER_TERMS
    progress = res["manifest"]["progress"]
    assert progress["accepted_for_evaluation"] == 2
    assert progress["terms_held_fields"] == 2
    assert progress["sheet_plan_eligible_fields"] == 0
    assert progress["sheet_ready_fields"] == 0
    assert progress["durable_new_fields"] == 0
    assert res["manifest"]["policy"]["raw_response_retention"] == "disabled_fail_closed"
    # No raw response/snippet in cache, ledger, checkpoints, export or CLI output.
    ledger = SerperLedger(exp / "serper_metadata_ledger")
    assert ledger.load_cache() == {}
    assert not ledger.cache_path.exists()
    for path in exp.rglob("*"):
        if path.is_file():
            text = path.read_text(encoding="utf-8", errors="replace")
            assert SNIPPET_MARKER not in text, f"restricted snippet persisted in {path}"
            assert SECRET not in text, f"secret persisted in {path}"
    assert SNIPPET_MARKER not in buf.getvalue()
    exported = res["exported_files"]
    assert exported["export_status"] == "success"
    assert exported["readback_verified"] is True
    exported_json = json.loads(pathlib.Path(exported["json_path"]).read_text(encoding="utf-8"))
    for ev in exported_json["results"][0]["all_evidence"]:
        assert "excerpt" not in ev and "result_title" not in ev
    # Evidence/provenance minimal facts are kept.
    ev_bpm = next(ev for ev in exported_json["results"][0]["all_evidence"] if ev["field"] == "bpm")
    assert ev_bpm["normalized_value"] == "150"
    assert ev_bpm["source_family"] == "tunebat"
    assert ev_bpm["evidence_url"].startswith("https://tunebat.com/")


def test_restricted_cache_is_not_reused_or_deleted_and_replay_is_blocked(tmp_path: pathlib.Path) -> None:
    cfg, db = _make_env(tmp_path, terms=False)
    _add_track(db, file_id="FILE_CACHE_BLOCK_1", artist="Da Tweekaz", title="Escape")
    exp = tmp_path / "exp_cache_block"
    ledger = SerperLedger(exp / "serper_metadata_ledger")
    ckey = SerperLedger.compute_cache_key(query="Da Tweekaz Escape BPM key")
    restricted = {
        ckey: {
            "q": "Da Tweekaz Escape BPM key",
            "response": {
                "searchParameters": {"q": "Da Tweekaz Escape BPM key"},
                "organic": [
                    {
                        "title": "Escape by Da Tweekaz - Tunebat",
                        "link": "https://tunebat.com/Info/Escape",
                        "snippet": f"{SNIPPET_MARKER} BPM: 150 | Key: 4A",
                    }
                ],
                "credits": 1,
            },
            "cached_utc": "2026-12-15T00:00:00+00:00",
            "ttl_seconds": 604800,
            "negative": False,
            "credits": 1,
        }
    }
    ledger.save_cache(restricted)
    before_bytes = ledger.cache_path.read_bytes()

    def exploding(q: str, _c: int) -> FakeResponse:
        raise AssertionError("network must not be called on blocked replay")

    res = run_serper_recovery_workflow(
        db, cfg, fields="bpm-key", cache_replay=True, export=False, export_dir=exp,
        http_transport=exploding, sleep_fn=lambda _s: None, refine=False,
    )
    assert res["results"][0]["accepted_fields"] == []
    assert res["manifest"]["progress"]["cached_queries"] == 0
    assert res["manifest"]["progress"]["stop_reason"] == "replay_requires_documented_retention_permission"
    # Existing user artifact is preserved untouched, not blindly deleted or reused.
    assert ledger.cache_path.read_bytes() == before_bytes


# ---------------------------------------------------------------------------
# 2. Reference-style counters: requested / corroborative / newly recovered / terms held
# ---------------------------------------------------------------------------


def test_terms_held_counters_distinguish_requested_corroborative_and_newly_recovered(tmp_path: pathlib.Path) -> None:
    cfg, db = _make_env(tmp_path, terms=False)
    _add_track(db, file_id="FILE_REF_A", artist="Gareth Emery", title="Saving Light (Hixxy Remix)")
    _add_track(db, file_id="FILE_REF_B", artist="Act of Rage", title="Living Fast")
    _seed_existing_bpm_candidate(db, "FILE_REF_B", "Act of Rage", "Living Fast", 158.0)

    def handler(q: str, _c: int) -> Dict[str, Any]:
        if "Saving Light" in q:
            return _tunebat_response(q, "Saving Light (Hixxy Remix) by Gareth Emery - Tunebat", "Saving-Light-Hixxy-Remix", "Key: 9A | BPM: 170")
        return _tunebat_response(q, "Living Fast by Act of Rage - Tunebat", "Living-Fast", "Key: 11A | BPM: 158")

    transport = Transport(handler)
    res = run_serper_recovery_workflow(
        db, cfg, fields="bpm-key", limit=2, allow_network=True, export=False,
        export_dir=tmp_path / "exp_ref", http_transport=transport, sleep_fn=lambda _s: None, refine=False,
    )
    by_fid = {r["file_id"]: r for r in res["results"]}
    # Saving Light: BPM + key requested and accepted for evaluation.
    assert by_fid["FILE_REF_A"]["accepted_fields"] == ["bpm", "key"]
    # Living Fast: BPM was already resolved locally, so the query asked for KEY only; BPM is corroborative.
    living = by_fid["FILE_REF_B"]
    assert living["requested_fields"] == ["key"]
    assert living["field_results"]["bpm"]["requested"] is False
    assert living["field_results"]["bpm"]["candidate_value"] == "158"
    assert living["field_results"]["key"]["candidate_value"] == "11A"
    progress = res["manifest"]["progress"]
    assert progress["accepted_by_resolver"] == 4
    assert progress["accepted_for_evaluation"] == 4
    assert progress["requested_accepted_fields"] == 3
    assert progress["corroborative_accepted_fields"] == 1
    assert progress["newly_recovered_candidate_fields"] == 3
    assert progress["terms_held_fields"] == 4
    assert progress["sheet_plan_eligible_fields"] == 0
    assert progress["sheet_ready_fields"] == 0
    assert progress["durable_new_fields"] == 0
    assert progress["conflicts"] == 0
    # Terms holds are never counted as metadata conflicts.
    for record in res["results"]:
        for fr in record["field_results"].values():
            assert fr.get("sheet_hold_reason") != "unresolved_metadata_conflict"
            assert "unresolved_metadata_conflict" not in (fr.get("holds") or [])
    assert progress["hold_taxonomy"]["permission_terms"] == 3
    assert progress["hold_taxonomy"]["metadata_conflict"] == 0


# ---------------------------------------------------------------------------
# 3. Shared origins and per-source decisions
# ---------------------------------------------------------------------------


def test_shared_origins_for_beatstats_beatport_songdata_tunebat_and_spotify() -> None:
    assert origin_of("beatstats") == origin_of("beatport") == "beatport"
    for fam in ("tunebat", "songdata", "songbpm", "getsongbpm", "spotify"):
        assert origin_of(fam) == "aggregator_bpm"
    assert classify_source("https://beatstats.com/track/dum/20642541")["source_family"] == "beatstats"
    assert classify_source("https://songdata.io/track/abc/DUM-by-Coone-Nasty")["source_family"] == "songdata"

    ident = recording_identity(artist="Coone", title="DUM", exact_match=True)
    obs_beatport_and_beatstats = [
        {"family": "beatport", "value": "155", "confidence": "MEDIUM", "url": "https://www.beatport.com/track/t/20642541", "identity": ident},
        {"family": "beatstats", "value": "155", "confidence": "MEDIUM", "url": "https://beatstats.com/track/dum/20642541", "identity": ident},
    ]
    resolved = resolve_field("bpm", obs_beatport_and_beatstats, identity=ident)
    assert resolved["state"] == "resolved"
    assert resolved["independent_origins"] == 1
    assert resolved["confidence"] == "MEDIUM"

    obs_tunebat_and_songdata = [
        {"family": "tunebat", "value": "170", "confidence": "MEDIUM", "url": "https://tunebat.com/Info/x", "identity": ident},
        {"family": "songdata", "value": "170", "confidence": "MEDIUM", "url": "https://songdata.io/track/x", "identity": ident},
    ]
    resolved2 = resolve_field("bpm", obs_tunebat_and_songdata, identity=ident)
    assert resolved2["independent_origins"] == 1
    assert resolved2["confidence"] == "MEDIUM"


def test_per_source_clearance_is_opt_in_and_spotify_never_durable(tmp_path: pathlib.Path) -> None:
    cfg, _db = _make_env(tmp_path, terms=True)
    tunebat_dec = source_use_permissions("tunebat", cfg)["decisions"]
    assert tunebat_dec["sheet_export"]["permitted"] is True
    spotify_dec = source_use_permissions("spotify", cfg)["decisions"]
    assert spotify_dec["durable_db_write"]["permitted"] is False
    cfg.set("SERPER_TERMS_CLEARED", "False")
    cfg.set("SERPER_CLEARED_SOURCES", "tunebat")
    assert source_use_permissions("tunebat", cfg)["decisions"]["sheet_export"]["permitted"] is True
    assert source_use_permissions("beatport", cfg)["decisions"]["sheet_export"]["permitted"] is False


def test_medium_or_high_confidence_never_bypasses_terms_gate(tmp_path: pathlib.Path) -> None:
    cfg, db = _make_env(tmp_path, terms=False)
    _add_track(db, file_id="FILE_GATE_1", artist="Da Tweekaz", title="Escape")

    def handler(q: str, _c: int) -> Dict[str, Any]:
        # Two different origins agree: resolver may reach HIGH, but terms still hold the write.
        return {
            "searchParameters": {"q": q},
            "organic": [
                {"position": 1, "title": "Escape by Da Tweekaz - Beatport", "link": "https://www.beatport.com/track/escape/1", "snippet": "BPM: 150 | Key: 4A"},
                {"position": 2, "title": "Escape by Da Tweekaz - Tunebat", "link": "https://tunebat.com/Info/Escape", "snippet": "BPM: 150 | Key: 4A"},
            ],
            "credits": 1,
        }

    res = run_serper_recovery_workflow(
        db, cfg, fields="bpm-key", allow_network=True, export=False,
        export_dir=tmp_path / "exp_gate", http_transport=Transport(handler),
        sleep_fn=lambda _s: None, refine=False,
    )
    fr = res["results"][0]["field_results"]
    assert fr["bpm"]["confidence"] in ("MEDIUM", "HIGH")
    assert fr["bpm"]["sheet_plan_eligible"] is False
    assert fr["key"]["sheet_plan_eligible"] is False
    assert res["manifest"]["progress"]["sheet_plan_eligible_fields"] == 0


# ---------------------------------------------------------------------------
# 4. Transport shapes, headers, auth stop and 403 batch fixture
# ---------------------------------------------------------------------------


def test_default_batch_size_one_request_shapes_headers_and_403_batch_stop(tmp_path: pathlib.Path) -> None:
    assert DEFAULT_BATCH_SIZE == 1
    parser = cli_main.build_parser()
    parsed = parser.parse_args(["serper-research"])
    assert parsed.batch_size == 1

    cfg, db = _make_env(tmp_path, terms=False)
    _add_track(db, file_id="FILE_SHAPE_1", artist="Da Tweekaz", title="Escape")

    def ok(q: str, _c: int) -> Dict[str, Any]:
        return _tunebat_response(q, "Escape by Da Tweekaz - Tunebat", "Escape", "BPM: 150 | Key: 4A")

    t_single = Transport(ok)
    res_single = run_serper_recovery_workflow(
        db, cfg, fields="bpm-key", allow_network=True, export=False,
        export_dir=tmp_path / "exp_single", http_transport=t_single, sleep_fn=lambda _s: None, refine=False,
    )
    assert len(t_single.calls) == 1
    body = t_single.calls[0]
    assert isinstance(body, dict)
    assert set(body) == {"q", "gl", "hl", "num"}
    headers = t_single.headers_seen[0]
    assert headers["X-API-KEY"] == SECRET
    assert headers["Content-Type"] == "application/json"
    assert headers["User-Agent"].startswith("MusicVault/")
    assert SECRET not in json.dumps(body)
    assert res_single["results"][0]["accepted_fields"] == ["bpm", "key"]

    # Batch array shape when explicitly requested with batch_size=2.
    cfg_b, db_b = _make_env(tmp_path / "batch_shape", terms=False)
    _add_track(db_b, file_id="FILE_SHAPE_2", artist="Da Tweekaz", title="Escape")
    _add_track(db_b, file_id="FILE_SHAPE_3", artist="Act of Rage", title="Living Fast")
    def ok_two(q: str, _c: int) -> Dict[str, Any]:
        if "Living Fast" in q:
            return _tunebat_response(q, "Living Fast by Act of Rage - Tunebat", "Living-Fast", "BPM: 158 | Key: 11A")
        return _tunebat_response(q, "Escape by Da Tweekaz - Tunebat", "Escape", "BPM: 150 | Key: 4A")
    t_batch = Transport(ok_two)
    run_serper_recovery_workflow(
        db_b, cfg_b, fields="bpm-key", limit=2, batch_size=2, allow_network=True, export=False,
        export_dir=tmp_path / "exp_batch_shape", http_transport=t_batch, sleep_fn=lambda _s: None, refine=False,
    )
    assert len(t_batch.calls) == 1 and isinstance(t_batch.calls[0], list) and len(t_batch.calls[0]) == 2

    # HTTP 403 on a batch request (offline fixture): one attempt, stop, no retry, no credits, no cache.
    cfg403, db403 = _make_env(tmp_path / "batch403", terms=False)
    _add_track(db403, file_id="FILE_403_A", artist="Da Tweekaz", title="Escape")
    _add_track(db403, file_id="FILE_403_B", artist="Act of Rage", title="Living Fast")
    exp403 = tmp_path / "exp_403_batch"
    t403 = Transport(lambda q, c: FakeResponse(403, "denied"))
    res403 = run_serper_recovery_workflow(
        db403, cfg403, fields="bpm-key", limit=2, batch_size=2, allow_network=True, export=False,
        export_dir=exp403, http_transport=t403, sleep_fn=lambda _s: None, refine=False,
    )
    assert len(t403.calls) == 1
    assert isinstance(t403.calls[0], list) and len(t403.calls[0]) == 2
    progress = res403["manifest"]["progress"]
    assert progress["stop_reason"] == "auth_error"
    assert progress["credits"]["reported_credits"] == 0
    assert progress["credits"]["estimated_credits"] == 0
    assert progress["credits"]["uncertain_credits"] == 0
    assert all(r["status"] == "stopped" for r in res403["results"])
    assert SerperLedger(exp403 / "serper_metadata_ledger").load_cache() == {}
    assert serper_research_exit_code(res403) == 1
    ledger_lines = (exp403 / "serper_metadata_ledger" / "serper_ledger.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(ledger_lines) == 1
    assert json.loads(ledger_lines[0])["http_status"] == 403


# ---------------------------------------------------------------------------
# 5. Durable cumulative budget and manual probe reconciliation
# ---------------------------------------------------------------------------


def _three_track_env(base: pathlib.Path, cap: str = "3"):
    cfg, db = _make_env(base, terms=False)
    cfg.set("SERPER_CUMULATIVE_CAP", cap)
    for i in range(3):
        _add_track(db, file_id=f"FILE_BUD_{i}", artist=f"Artist {i}", title=f"Track {i}")
    return cfg, db


def _budget_handler(q: str, _c: int) -> Dict[str, Any]:
    for i in range(3):
        if f"Track {i}" in q:
            return _tunebat_response(
                q, f"Track {i} by Artist {i} - Tunebat", f"Track-{i}", "BPM: 150 | Key: 4A"
            )
    return _tunebat_response(q, "Unknown by Unknown - Tunebat", "Unknown", "BPM: 150 | Key: 4A")


def test_cumulative_budget_survives_new_run_ids_and_fresh_export_dirs(tmp_path: pathlib.Path) -> None:
    cfg, db = _three_track_env(tmp_path, cap="3")
    t1 = Transport(_budget_handler)
    res1 = run_serper_recovery_workflow(
        db, cfg, fields="bpm-key", limit=3, batch_size=1, max_credits=2, allow_network=True,
        export=False, export_dir=tmp_path / "exp_budget_a", run_id="run_a",
        http_transport=t1, sleep_fn=lambda _s: None, refine=False,
    )
    assert len(t1.calls) == 2
    assert res1["manifest"]["progress"]["cumulative_budget"]["committed_credits"] == 2
    assert res1["manifest"]["progress"]["cumulative_budget"]["remaining_credits"] == 1

    # New run ID and fresh export dir: budget continuity is kept (only 1 credit remains).
    cfg.set("EXPORT_DIR", str(tmp_path / "exp_budget_b"))
    t2 = Transport(_budget_handler)
    res2 = run_serper_recovery_workflow(
        db, cfg, fields="bpm-key", limit=3, batch_size=1, max_credits=3, allow_network=True,
        export=False, export_dir=tmp_path / "exp_budget_b", run_id="run_b",
        http_transport=t2, sleep_fn=lambda _s: None, refine=False,
    )
    assert len(t2.calls) == 1
    snap = res2["manifest"]["progress"]["cumulative_budget"]
    assert snap["committed_credits"] == 3 and snap["remaining_credits"] == 0
    assert snap["runs_recorded"] == 2
    assert pathlib.Path(snap["path"]).parent == cfg.config_dir
    assert serper_research_exit_code(res2) == 1

    # Third fresh export dir: cap reached before any network call.
    t3 = Transport(lambda q, c: (_ for _ in ()).throw(AssertionError("cap must block network")))
    res3 = run_serper_recovery_workflow(
        db, cfg, fields="bpm-key", limit=3, max_credits=5, allow_network=True,
        export=False, export_dir=tmp_path / "exp_budget_c", run_id="run_c",
        http_transport=t3, sleep_fn=lambda _s: None, refine=False,
    )
    assert t3.calls == []
    assert res3["manifest"]["progress"]["stop_reason"] == "credit_cap_reached"
    assert res3["manifest"]["progress"]["cumulative_budget"]["committed_credits"] == 3


def test_manual_probe_reconciliation_and_unreadable_budget_store_fail_closed(tmp_path: pathlib.Path) -> None:
    cfg, db = _three_track_env(tmp_path / "probe", cap="6")
    buf = io.StringIO()
    with redirect_stdout(buf):
        snap = run_serper_budget(
            cfg,
            add_probes=["successful_retry:3", "owner_direct_diagnostic:1", "failed_batch_403:0"],
            probe_note="manual reconciliation",
        )
    assert snap["committed_credits"] == 4
    assert snap["remaining_credits"] == 2
    assert snap["manual_probe_credits"] == 4
    assert "cap=6" in buf.getvalue() and "remaining=2" in buf.getvalue()
    # Remaining cumulative budget (2) clamps a larger per-run request to 2 calls.
    t = Transport(_budget_handler)
    res = run_serper_recovery_workflow(
        db, cfg, fields="bpm-key", limit=3, batch_size=1, max_credits=6, allow_network=True,
        export=False, export_dir=tmp_path / "exp_probe", http_transport=t,
        sleep_fn=lambda _s: None, refine=False,
    )
    assert len(t.calls) == 2
    assert res["manifest"]["progress"]["cumulative_budget"]["committed_credits"] == 6
    assert res["manifest"]["progress"]["cumulative_budget"]["remaining_credits"] == 0

    # Unreadable budget store fails closed before any network call.
    cfg_bad, db_bad = _three_track_env(tmp_path / "badbudget", cap="6")
    bad_file = tmp_path / "badbudget" / "budget.json"
    bad_file.write_text("{not valid json", encoding="utf-8")
    cfg_bad.set("SERPER_BUDGET_FILE", str(bad_file))
    t_bad = Transport(lambda q, c: (_ for _ in ()).throw(AssertionError("unreadable budget must block network")))
    res_bad = run_serper_recovery_workflow(
        db_bad, cfg_bad, fields="bpm-key", limit=1, allow_network=True, export=False,
        export_dir=tmp_path / "exp_badbudget", http_transport=t_bad,
        sleep_fn=lambda _s: None, refine=False,
    )
    assert t_bad.calls == []
    assert res_bad["manifest"]["progress"]["stop_reason"] == "budget_store_unreadable"
    assert serper_research_exit_code(res_bad) == 1

    # CLI error on malformed probe.
    buf2 = io.StringIO()
    with redirect_stdout(buf2):
        err = run_serper_budget(cfg, add_probes=["bad-probe-without-credits"])
    assert err.get("error")


# ---------------------------------------------------------------------------
# 6. Refinement, edition safety and field-specific key hold
# ---------------------------------------------------------------------------


def test_refinement_is_single_bounded_unless_domain_permitted(tmp_path: pathlib.Path) -> None:
    identity = canonical_identity("Coone", "DUM")
    q_default = build_refinement_queries(identity, ["key"])
    assert len(q_default) == 1
    assert q_default[0] == '"DUM" Coone key'
    assert "site:" not in q_default[0]
    assert "170" not in q_default[0] and "9A" not in q_default[0]
    q_permitted = build_refinement_queries(identity, ["bpm", "key"], permitted_domains=("tunebat.com",))
    assert len(q_permitted) == 1 and q_permitted[0].endswith("site:tunebat.com")
    q_isrc = build_refinement_queries(identity, ["key"], isrc="NLXV51800123", feature_credits=["Nasty"])
    assert len(q_isrc) == 1 and "NLXV51800123" in q_isrc[0] and "Nasty" in q_isrc[0]
    q_bad_isrc = build_refinement_queries(identity, ["key"], isrc="not-an-isrc")
    assert "not-an-isrc" not in q_bad_isrc[0]

    # Workflow: one refinement maximum per track when the first pass gets no data for the field.
    cfg, db = _make_env(tmp_path, terms=False)
    _add_track(db, file_id="FILE_REFINE_1", artist="Coone", title="DUM")
    calls: List[Dict[str, Any]] = []

    def no_data_handler(q: str, call: int) -> Dict[str, Any]:
        calls.append({"q": q})
        return {
            "searchParameters": {"q": q},
            "organic": [
                {"position": 1, "title": "DUM by Coone - Tunebat", "link": "https://tunebat.com/Info/DUM", "snippet": "DUM track page"}
            ],
            "credits": 1,
        }

    t = Transport(no_data_handler)
    res = run_serper_recovery_workflow(
        db, cfg, fields="bpm-key", allow_network=True, export=False,
        export_dir=tmp_path / "exp_refine", http_transport=t, sleep_fn=lambda _s: None, refine=True,
    )
    assert len(t.calls) == 2
    queries = res["results"][0]["queries"]
    assert [q["key"] for q in queries] == ["FILE_REFINE_1:p1", "FILE_REFINE_1:p2"]
    assert "site:" not in queries[1]["query"]
    assert res["manifest"]["progress"]["attempted_queries"] == 2
    assert res["results"][0]["reason"] == "no_eligible_metadata_in_returned_results"


def test_wrong_remix_extended_and_mixed_cut_are_rejected() -> None:
    identity = canonical_identity("Coone", "DUM")
    wrong_titles = [
        "DUM (Coone Extended Mix) by Coone - Beatport",
        "DUM (Coone Radio Edit) by Coone - Beatport",
        "DUM (Coone Mixed Cut) by Coone - Beatport",
        "DUM (Hixxy Remix) by Coone - Tunebat",
        "DUM (Short Cut) by Coone - Beatport",
    ]
    for title in wrong_titles:
        ex = extract_from_response(
            {"organic": [{"title": title, "link": "https://www.beatport.com/track/t/20642541", "snippet": "BPM: 155 | Key: 1A"}]},
            identity=identity,
        )
        assert not ex["accepted_results"], f"wrong edition accepted: {title}"
        assert not ex["evidence"], f"wrong edition evidence accepted: {title}"
    # The exact unedited recording is still accepted.
    ok = extract_from_response(
        {"organic": [{"title": "DUM by Coone - Beatport", "link": "https://www.beatport.com/track/t/23214562", "snippet": "BPM: 155 | Key: 1A"}]},
        identity=identity,
    )
    assert ok["accepted_results"]


def test_conflicting_edition_keys_hold_key_but_keep_bpm_separately(tmp_path: pathlib.Path) -> None:
    cfg, db = _make_env(tmp_path, terms=False)
    _add_track(db, file_id="FILE_DUM_1", artist="Coone", title="DUM")

    def handler(q: str, _c: int) -> Dict[str, Any]:
        return {
            "searchParameters": {"q": q},
            "organic": [
                {"position": 1, "title": "DUM by Coone - Beatport", "link": "https://www.beatport.com/track/t/23214562", "snippet": "BPM: 155 | Key: 1A"},
                {"position": 2, "title": "DUM by Coone & Nasty - SongData", "link": "https://songdata.io/track/abc/DUM-by-Coone-Nasty", "snippet": "BPM: 155 | Key: 3B"},
            ],
            "credits": 1,
        }

    res = run_serper_recovery_workflow(
        db, cfg, fields="bpm-key", allow_network=True, export=False,
        export_dir=tmp_path / "exp_dum", http_transport=Transport(handler),
        sleep_fn=lambda _s: None, refine=False,
    )
    fr = res["results"][0]["field_results"]
    assert fr["bpm"]["candidate_value"] == "155"
    assert fr["bpm"]["resolver_decision"] == "accepted"
    assert fr["key"]["resolver_decision"] == "conflict"
    assert fr["key"]["candidate_value"] == ""
    assert fr["key"]["sheet_plan_eligible"] is False
    assert "key" in res["results"][0]["conflicts"]
    # Key stays held; BPM is separately evaluated but terms-held (no Sheet-ready field).
    assert res["manifest"]["progress"]["sheet_plan_eligible_fields"] == 0
    assert res["manifest"]["progress"]["terms_held_fields"] == 1


# ---------------------------------------------------------------------------
# 7. Export paths, readback, zero-row reason and partial/failure status
# ---------------------------------------------------------------------------


def test_export_cli_prints_real_paths_zero_row_reason_and_handles_failure(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, db = _make_env(tmp_path, terms=False)
    _add_track(db, file_id="FILE_EXP_1", artist="Da Tweekaz", title="Escape")
    cfg.save()
    monkeypatch.setenv("MUSICVAULT_CONFIG_DIR", str(cfg.config_dir))
    monkeypatch.setenv("MUSICVAULT_DEFAULT_EXPORT_DIR", str(tmp_path / "default_exports"))
    monkeypatch.delenv("SERPER_API_KEY", raising=False)
    exp = tmp_path / "cli_exp"

    # Dry-run: zero result rows -> JSON written, CSV explicitly not written with a reason.
    buf = io.StringIO()
    with redirect_stdout(buf):
        res_dry = run_serper_research(
            cfg, db, fields="bpm-key", dry_run=True, export=True, export_dir=exp
        )
    out = buf.getvalue()
    exported = res_dry["exported_files"]
    assert exported["export_status"] == "success"
    assert exported["json_status"] == "written_verified"
    assert exported["csv_status"] == "not_written_no_result_rows"
    assert exported["manifest_status"] == "updated"
    assert exported["readback_verified"] is True
    assert exported["json_path"] in out
    assert "no result rows; CSV not written" in out
    assert "manifest: updated" in out
    assert "directory:" in out and exported["directory"] in out
    assert pathlib.Path(exported["json_path"]).is_file()
    # Contextual run subfolder under the export root, not mixing old reports.
    assert pathlib.Path(exported["directory"]).parent.name == "serper_metadata_recovery"
    pointer = cfg.config_dir / "serper_latest_export.json"
    assert pointer.is_file() and SNIPPET_MARKER not in pointer.read_text(encoding="utf-8")
    assert json.loads(pointer.read_text(encoding="utf-8"))["json_path"] == exported["json_path"]

    # Live transient run with rows: real CSV path printed and verified.
    def handler(q: str, _c: int) -> Dict[str, Any]:
        return _tunebat_response(q, "Escape by Da Tweekaz - Tunebat", "Escape", "BPM: 150 | Key: 4A")

    buf2 = io.StringIO()
    with redirect_stdout(buf2):
        res_live = run_serper_research(
            cfg, db, fields="bpm-key", allow_network=True, export=True, export_dir=exp / "live",
            resume="export_live", http_transport=Transport(handler), sleep_fn=lambda _s: None,
        )
    out2 = buf2.getvalue()
    ex2 = res_live["exported_files"]
    assert ex2["export_status"] == "success"
    assert ex2["csv_status"] == "written_verified"
    assert ex2["csv_path"] and pathlib.Path(ex2["csv_path"]).is_file()
    assert ex2["json_path"] in out2 and ex2["csv_path"] in out2
    assert "status: SUCCESS" in out2

    # Partial delivery: files exist but manifest was not updated.
    partial_dir = tmp_path / "partial"
    partial_dir.mkdir()
    pj = partial_dir / "report.json"
    pj.write_text(json.dumps({"ok": True}), encoding="utf-8")
    partial = _verify_export_files(
        {"json_path": str(pj), "csv_path": "", "manifest_updated": False, "directory": str(partial_dir)},
        expected_rows=2,
    )
    assert partial["export_status"] == "partial"
    assert "manifest_not_updated" in partial["issues"] and "csv_not_written_for_rows" in partial["issues"]

    # Export failure: explicit failure status and exit code 2, research result still returned.
    def boom(*_a: Any, **_k: Any) -> Dict[str, Any]:
        raise OSError("disk full")

    monkeypatch.setattr("musicvault.core.serper_workflow.write_export_pair", boom)
    buf3 = io.StringIO()
    with redirect_stdout(buf3):
        res_fail = run_serper_research(cfg, db, fields="bpm-key", dry_run=True, export=True, export_dir=tmp_path / "fail")
    assert res_fail["exported_files"]["export_status"] == "failed"
    assert "status: FAILED" in buf3.getvalue()
    assert serper_research_exit_code(res_fail) == 2
    assert res_fail["manifest"]["report"]["exported"] is False


# ---------------------------------------------------------------------------
# 8. Normal research terms gate, missing/disabled key
# ---------------------------------------------------------------------------


def test_normal_research_requires_terms_for_persistent_candidates_and_missing_key_exit(tmp_path: pathlib.Path) -> None:
    cfg, db = _make_env(tmp_path, terms=False, enabled=True)
    _add_track(db, file_id="FILE_NR_GATE_1", artist="Da Tweekaz", title="Escape")
    track = db.get_track("FILE_NR_GATE_1")
    exploding = Transport(lambda q, c: (_ for _ in ()).throw(AssertionError("terms gate must block network")))
    cands, audit = serper_candidates_for_track(cfg, db, track, http_transport=exploding)
    assert cands == []
    assert audit["reason"] == "terms_not_cleared_no_persistent_candidates"
    assert exploding.calls == []

    # Missing key with allow-network: zero network, meaningful exit code 1.
    cfg2, db2 = _make_env(tmp_path / "nokey", key=None, terms=False)
    _add_track(db2, file_id="FILE_NR_GATE_2", artist="Da Tweekaz", title="Escape")
    buf = io.StringIO()
    with redirect_stdout(buf):
        res = run_serper_research(
            cfg2, db2, fields="bpm-key", allow_network=True, export=False,
            http_transport=exploding, sleep_fn=lambda _s: None,
        )
    assert res["manifest"]["progress"]["stop_reason"] == "missing_serper_api_key"
    assert res["manifest"]["progress"]["attempted_queries"] == 0
    assert serper_research_exit_code(res) == 1


# ---------------------------------------------------------------------------
# 9. Stage D deterministic read-only selection tool
# ---------------------------------------------------------------------------


def _pilot_env(tmp_path: pathlib.Path):
    cfg, db = _make_env(tmp_path, terms=False)
    genres = ["Hardstyle", "Hardcore", "Happy Hardcore", "Rawstyle", "Euphoric"]
    roles = ["source", "vault"]
    for i in range(30):
        artist = f"Pilot Artist {i:02d}"
        if i % 5 == 0:
            title = f"Pilot Track {i:02d} (Extended Mix)"
        elif i % 7 == 0:
            title = f"Pilot Track {i:02d} (Some DJ Remix)"
        else:
            title = f"Pilot Track {i:02d}"
        candidates = []
        if i % 4 != 0:  # every 4th track has no candidates -> previous failure bucket
            candidates = [
                Candidate(
                    provider="MusicBrainz",
                    source_family="musicbrainz",
                    title=title,
                    artists=[artist],
                    genre=[genres[i % len(genres)]],
                    verification="Exact title/artist match",
                    match_confidence="exact",
                    content_version="v1",
                )
            ]
        _add_track(db, file_id=f"FILE_PILOT_{i:02d}", artist=artist, title=title, role=roles[i % 2], candidates=candidates)
        if roles[i % 2] == "vault":
            # Root membership uses the canonical "destination" role for Vault members.
            with db._get_connection() as conn:
                conn.execute("UPDATE root_membership SET role='destination' WHERE file_id=?", (f"FILE_PILOT_{i:02d}",))
                conn.commit()
    # Duplicate identity under a different exact ID must be removed deterministically.
    _add_track(
        db,
        file_id="FILE_PILOT_DUP",
        artist="Pilot Artist 03",
        title="Pilot Track 03",
        role="source",
        candidates=[
            Candidate(
                provider="MusicBrainz", source_family="musicbrainz", title="Pilot Track 03",
                artists=["Pilot Artist 03"], genre=["Hardstyle"], verification="Exact title/artist match",
                match_confidence="exact", content_version="v1",
            )
        ],
    )
    # Optional separate legacy classification regression track.
    _add_track(db, file_id="FILE_LEGACY_ENDLESS", artist="Bumloco & THRYZE", title="endless days", role="vault")
    with db._get_connection() as conn:
        conn.execute("UPDATE root_membership SET role='destination' WHERE file_id='FILE_LEGACY_ENDLESS'")
        conn.commit()
    return cfg, db


def test_pilot_selection_is_deterministic_diverse_read_only_and_never_invents_ids(tmp_path: pathlib.Path) -> None:
    cfg, db = _pilot_env(tmp_path)
    pre_sha = hashlib.sha256(cfg.db_path.read_bytes()).hexdigest()
    exclude = ["FILE_PILOT_00", "FILE_PILOT_01", "FILE_PILOT_02"]
    legacy = ["FILE_LEGACY_ENDLESS"]
    report1 = select_pilot_tracks(db, cfg, limit=25, scope="all", fields="bpm-key", exclude_ids=exclude, legacy_regression_ids=legacy)
    report2 = select_pilot_tracks(db, cfg, limit=25, scope="all", fields="bpm-key", exclude_ids=exclude, legacy_regression_ids=legacy)
    ids1 = [e["file_id"] for e in report1["selection"]]
    ids2 = [e["file_id"] for e in report2["selection"]]
    assert ids1 == ids2
    assert len(ids1) == 25 == len(set(ids1))
    assert not (set(ids1) & set(exclude))
    assert "FILE_LEGACY_ENDLESS" not in ids1 and "FILE_PILOT_DUP" not in ids1
    assert {e["role"] for e in report1["selection"]} == {"source", "vault"}
    assert {e["edition"] for e in report1["selection"]} >= {"standard", "remix_or_edit"}
    assert any(e["previous_failure"] for e in report1["selection"])
    genres = {e["genre"] for e in report1["selection"] if e["genre"] != "unknown"}
    assert len(genres) >= 3
    scope = report1["available_scope"]
    # 3 benchmark/owner-supplied excluded IDs plus the optional legacy regression ID.
    assert scope["excluded_by_explicit_id"] == 4
    assert scope["duplicates_removed"] >= 1
    assert scope["shortfall_vs_limit"] == 0
    assert all(e["query_guard"] == "ok" for e in report1["selection"])
    for entry in report1["selection"]:
        assert entry["file_id"] not in entry["query"]
        assert "BPM" in entry["query"] and "key" in entry["query"]
    legacy_rows = report1["legacy_regression_optional"]
    assert len(legacy_rows) == 1 and legacy_rows[0]["found_in_db"] is True
    assert "not a verified subgenre" in legacy_rows[0]["note"]
    # Read-only: DB bytes unchanged, zero network.
    assert hashlib.sha256(cfg.db_path.read_bytes()).hexdigest() == pre_sha

    # Shortfall is reported honestly; no invented IDs.
    cfg_small, db_small = _make_env(tmp_path / "small", terms=False)
    _add_track(db_small, file_id="FILE_SMALL_1", artist="A", title="One")
    small = select_pilot_tracks(db_small, cfg_small, limit=25, fields="bpm-key")
    assert len(small["selection"]) == 1
    assert small["available_scope"]["shortfall_vs_limit"] == 24
    assert small["available_scope"]["shortfall_note"]

    # IDs file never overwrites; export pair writes JSON/CSV.
    ids_path = tmp_path / "pilot_ids.txt"
    write_ids_file(ids_path, report1["selection"])
    assert ids_path.read_text(encoding="utf-8").splitlines() == ids1
    with pytest.raises(FileExistsError):
        write_ids_file(ids_path, report1["selection"])
    exported = export_pilot_selection(report1, config=cfg, directory=tmp_path / "pilot_export")
    assert exported["json_path"] and pathlib.Path(exported["json_path"]).is_file()
    assert exported["csv_path"] and pathlib.Path(exported["csv_path"]).is_file()
    loaded = json.loads(pathlib.Path(exported["json_path"]).read_text(encoding="utf-8"))
    assert [e["file_id"] for e in loaded["selection"]] == ids1


def test_pilot_selection_cli_missing_db_is_hold_and_real_cli_writes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, db = _pilot_env(tmp_path / "cli")
    cfg.save()
    monkeypatch.setenv("MUSICVAULT_CONFIG_DIR", str(cfg.config_dir))
    monkeypatch.setenv("MUSICVAULT_DEFAULT_EXPORT_DIR", str(tmp_path / "cli_exports"))
    out_ids = tmp_path / "cli_ids.txt"
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cli_main.main([
            "serper-pilot-select", "--limit", "25", "--scope", "all", "--fields", "bpm-key",
            "--exclude-id", "FILE_PILOT_00", "--exclude-id", "FILE_PILOT_01", "--exclude-id", "FILE_PILOT_02",
            "--legacy-regression-id", "FILE_LEGACY_ENDLESS", "--ids-out", str(out_ids),
            "--export-dir", str(tmp_path / "cli_exports"),
        ])
    assert code == 0
    assert out_ids.is_file() and len(out_ids.read_text(encoding="utf-8").splitlines()) == 25
    assert "STAGE D PILOT SELECTION" in buf.getvalue()
    assert "Selected exact IDs:    25" in buf.getvalue()
    # Fresh DB path missing: hold, no database creation, no invented IDs.
    empty_cfg_dir = tmp_path / "no_db_cfg"
    empty_cfg_dir.mkdir()
    monkeypatch.setenv("MUSICVAULT_CONFIG_DIR", str(empty_cfg_dir))
    buf2 = io.StringIO()
    with redirect_stdout(buf2):
        code2 = cli_main.main(["serper-pilot-select", "--limit", "25"])
    assert code2 == 1
    assert not (empty_cfg_dir / "musicvault.db").exists()
    assert "never creates or invents IDs" in buf2.getvalue()


def test_status_reports_retention_and_cumulative_budget_without_network(tmp_path: pathlib.Path) -> None:
    cfg, _db = _make_env(tmp_path, terms=False)
    buf = io.StringIO()
    with redirect_stdout(buf):
        status = run_serper_status(cfg)
    out = buf.getvalue()
    assert status["network_calls"] == 0
    assert "FAIL-CLOSED" in out
    assert "Cumulative budget:" in out
    assert "none (all Serper-discovered sources not cleared)" in out
    assert SECRET not in out
