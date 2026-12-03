"""v2.1.0 targeted metadata resolution & recovery tests (fixtures only, zero network calls).

Covers the first-production-smoke defects: analyzer-version freshness vs file freshness, targeted
acoustic scheduling independent of research terminal state, no same-version retries, HDRR
track-vs-artist lookup classification, effective provider policy, per-field actions, targeted
read-only diagnostics, and the parent-folder route rule reported separately from full verification.

Nothing here is a live validation run; every stage runner is a local fixture.
"""
import json
from pathlib import Path

import pytest

from musicvault.cli.commands import run_diagnose
from musicvault.config import Config
from musicvault.core import validation as V
from musicvault.core.acoustic import ACOUSTIC_ANALYZER_VERSION
from musicvault.core.acoustic_audit import audit_acoustic_evidence
from musicvault.core.acoustic_evidence import (
    CURRENCY_CURRENT,
    CURRENCY_FAILED,
    CURRENCY_MISSING,
    CURRENCY_STALE_ANALYZER,
    candidate_analyzer_version_is_current,
)
from musicvault.core.artist_rules import ensure_default_artist_rules
from musicvault.core.provider_policy import effective_provider_policy
from musicvault.core.sheets_sync import _acoustic_evidence_is_current
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata
from musicvault.providers.base import ProviderCallOutcome, ProviderStatus
from musicvault.providers.hdrr import HDRRProvider


# ---------------------------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------------------------

def _cfg(tmp_path) -> Config:
    cfg = Config(tmp_path)
    cfg.set("SOURCE_FOLDER_ID", "root_source")
    cfg.set("VAULT_FOLDER_ID", "root_vault")
    return cfg


def _db(cfg: Config) -> Database:
    db = Database(cfg.db_path)
    ensure_default_artist_rules(db)
    return db


def _sql(db: Database, sql: str, params=()):
    with db._get_connection() as conn, conn:
        conn.execute(sql, params)


def _rows(db: Database, sql: str, params=()):
    with db._get_connection() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _member(db: Database, fid: str, role: str = "source", root: str = "root_source"):
    with db._get_connection() as conn, conn:
        conn.execute(
            """
            INSERT INTO root_membership(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous)
            VALUES (?, ?, ?, 'folder_1', '["folder_1"]', 1, 0)
            ON CONFLICT(role, root_id, file_id) DO NOTHING
            """,
            (role, root, fid),
        )


def _track(db: Database, fid: str, *, artist="Da Tweekaz", title="Wolves", version="v1", live=True):
    db.save_track(
        Track(
            fid,
            f"{artist} - {title}.flac",
            is_live_source=live,
            metadata=TrackMetadata(
                version=version,
                artist=artist,
                title=title,
                duration=200.0,
                identity_origin="embedded",
                identity_confidence="verified_embedded",
            ),
        )
    )
    _member(db, fid)
    _sql(
        db,
        "UPDATE tracks SET hydration_status='success', hydration_version=?, "
        "hydration_method='embedded_ranged', hydration_attempts=1 WHERE file_id=?",
        (version, fid),
    )


def _cand(*, genre=("Euphoric Hardstyle",), bpm=160.0, key="8A", verification="Duration supported"):
    return Candidate(
        "MusicBrainz",
        "Wolves",
        ["Da Tweekaz"],
        duration=200.0,
        bpm=bpm,
        key=key,
        genre=list(genre),
        verification=verification,
        source_family="musicbrainz",
    )


def _researched(db: Database, fid: str, *, candidates=None, status="success", version="v1", times=1):
    cands = [_cand()] if candidates is None else list(candidates)
    for _ in range(times):
        db.update_research_result(fid, status, version, candidates=cands, provider_calls={})


def _analysis(
    db: Database,
    fid: str,
    *,
    version="v1",
    status="completed",
    bpm=160,
    key="8A",
    bpm_confidence="HIGH",
    key_confidence="HIGH",
    analyzer_version=ACOUSTIC_ANALYZER_VERSION,
):
    db.save_acoustic_analysis(
        {
            "file_id": fid,
            "content_version": version,
            "status": status,
            "bpm": bpm,
            "bpm_confidence": bpm_confidence,
            "key": key,
            "key_confidence": key_confidence,
            "analyzer_version": analyzer_version,
        }
    )


def _by_id(plan):
    return {r["file_id"]: r for r in plan["records"]}


def _recorder(calls):
    def _run(name):
        def inner(tracks):
            calls.append((name, [t.file_id for t in tracks]))
            return {"attempted": len(tracks)}

        return inner

    return _run


# ---------------------------------------------------------------------------------------------
# Acoustic evidence validity and scheduling
# ---------------------------------------------------------------------------------------------

def test_old_analyzer_version_is_not_current_and_is_scheduled(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "old_key")
    _researched(db, "old_key", candidates=[_cand(bpm=160, key=None)])
    _analysis(db, "old_key", key="", key_confidence="LOW", analyzer_version="2.0.6.3")

    record = _by_id(V.plan_validation(db, cfg))["old_key"]
    evidence = record["acoustic_evidence"]
    assert evidence["content_version_matches"] is True
    assert evidence["analyzer_version_matches"] is False
    assert evidence["currency"] == CURRENCY_STALE_ANALYZER
    assert record["pending_stage"] == V.STAGE_ACOUSTIC
    assert record["stages"]["acoustic"]["reason"].startswith("analyzer_version_stale:2.0.6.3->")

    with db._get_connection() as conn:
        audit = audit_acoustic_evidence(conn)
    assert audit["analyses"]["by_currency"][CURRENCY_STALE_ANALYZER] == 1
    assert audit["analyses"]["current_evidence"] == 0
    assert audit["analyses"]["stale_analyzer_version"] == 1
    assert audit["reanalysis"]["files_requiring_targeted_reanalysis"] == 1


def test_current_analysis_is_reused_without_another_analysis(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "fresh")
    _researched(db, "fresh")
    _analysis(db, "fresh")

    plan = V.plan_validation(db, cfg)
    record = _by_id(plan)["fresh"]
    assert record["acoustic_evidence"]["currency"] == CURRENCY_CURRENT
    assert record["stages"]["acoustic"]["state"] == "complete"
    assert record["verdict"] == V.VERDICT_VERIFIED
    assert record["pending_stage"] == ""
    assert plan["summary"]["pending_stages"]["acoustic"] == 0

    calls = []
    dry = V.run_validation(db=db, config=cfg, dry_run=True, drive=object())
    assert dry["batch"]["selected"] == 0
    assert calls == []


def test_current_low_confidence_is_held_not_retried(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "low_key")
    _researched(db, "low_key", candidates=[_cand(bpm=160, key=None)])
    _analysis(db, "low_key", key="", key_confidence="LOW")

    record = _by_id(V.plan_validation(db, cfg))["low_key"]
    assert record["stages"]["acoustic"]["state"] == "complete"
    assert record["pending_stage"] == ""
    assert record["verdict"] == V.VERDICT_HELD
    assert record["verdict_reason"] == "acoustic_evidence_insufficient_no_retry"
    assert record["field_actions"]["key"]["action"] == "held"


def test_current_decode_failure_is_explicit_and_not_requeued(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "decode")
    _researched(db, "decode", candidates=[_cand(bpm=None, key=None)])
    _analysis(db, "decode", status="decode_error", bpm=None, key="", bpm_confidence="LOW", key_confidence="LOW")

    record = _by_id(V.plan_validation(db, cfg))["decode"]
    assert record["acoustic_evidence"]["currency"] == CURRENCY_FAILED
    assert record["stages"]["acoustic"]["state"] == "insufficient"
    assert record["pending_stage"] == ""
    assert record["verdict"] == V.VERDICT_HELD
    assert record["verdict_reason"] == "acoustic_analysis_decode_error"


def test_genre_only_gap_does_not_schedule_audio_analysis(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "no_genre")
    _researched(db, "no_genre", candidates=[_cand(genre=(), bpm=160, key="8A")])

    record = _by_id(V.plan_validation(db, cfg))["no_genre"]
    assert record["stages"]["acoustic"]["state"] == "pending"
    assert record["acoustic_evidence"]["currency"] == CURRENCY_MISSING
    assert record["pending_stage"] == ""  # missing genre alone never triggers audio analysis
    assert record["field_actions"]["genre"]["action"] in ("held", "research_due")
    assert record["verdict"] != V.VERDICT_VERIFIED


def test_terminal_no_match_can_still_run_targeted_acoustic(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "no_match")
    _researched(db, "no_match", candidates=[], status="no_match")

    record = _by_id(V.plan_validation(db, cfg))["no_match"]
    assert record["verdict"] == V.VERDICT_PENDING
    assert record["pending_stage"] == V.STAGE_ACOUSTIC

    calls = []

    def acoustic(tracks):
        calls.append([t.file_id for t in tracks])
        _analysis(db, tracks[0].file_id, key="8A")
        return {"attempted": len(tracks)}

    result = V.run_validation(
        cfg,
        db,
        scope="library",
        limit=5,
        drive=object(),
        stage_runners={"hydration": _recorder([])("hydration"), "research": _recorder([])("research"), "acoustic": acoustic},
    )
    assert calls == [["no_match"]]
    assert result["stages"]["research"] == {"selected": 0, "skipped": "no_track_needs_stage"}
    assert result["stages"]["acoustic"]["selected"] == 1


def test_stale_analyzer_recovery_runs_acoustic_only_and_preserves_research(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "recover")
    _researched(db, "recover", candidates=[_cand(bpm=160, key=None)], times=2)
    _analysis(db, "recover", key="", key_confidence="LOW", analyzer_version="2.0.6.2")
    before = _rows(db, "SELECT research_attempts, research_status FROM tracks WHERE file_id='recover'")[0]

    calls = []

    def acoustic(tracks):
        calls.append([t.file_id for t in tracks])
        _analysis(db, tracks[0].file_id, key="8A")
        return {"attempted": len(tracks)}

    V.run_validation(
        cfg,
        db,
        scope="library",
        limit=5,
        drive=object(),
        stage_runners={"hydration": _recorder([])("hydration"), "research": _recorder([])("research"), "acoustic": acoustic},
    )
    after = _rows(db, "SELECT research_attempts, research_status FROM tracks WHERE file_id='recover'")[0]
    assert calls == [["recover"]]  # no blanket research reset
    assert after == before
    record = _by_id(V.plan_validation(db, cfg))["recover"]
    assert record["acoustic_evidence"]["currency"] == CURRENCY_CURRENT
    assert record["stages"]["acoustic"]["state"] == "complete"


def test_interrupted_acoustic_pass_is_resumable_and_checkpointed(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "interrupt")
    _researched(db, "interrupt", candidates=[_cand(bpm=160, key=None)])
    _analysis(db, "interrupt", key="", key_confidence="LOW", analyzer_version="2.0.6.4")

    def interrupted(tracks):
        raise KeyboardInterrupt

    result = V.run_validation(
        cfg,
        db,
        scope="library",
        limit=5,
        drive=object(),
        stage_runners={
            "hydration": _recorder([])("hydration"),
            "research": _recorder([])("research"),
            "acoustic": interrupted,
        },
    )
    assert result["interrupted"] is True
    run = db.get_validation_run(result["run_id"])
    assert run["status"] == "interrupted"
    work = db.get_validation_work(result["run_id"])
    assert any(row["stage"] == "acoustic" and row["status"] == "interrupted" for row in work)


def test_stale_acoustic_candidate_is_blocked_from_live_writes(tmp_path):
    old = Candidate(
        "Local Acoustic DSP",
        "Wolves",
        ["Da Tweekaz"],
        bpm=160.0,
        key="8A",
        verification="Duration supported",
        source_family="local_acoustic",
        source_metadata={"analyzer_version": "2.0.6.3"},
    )
    new = Candidate(
        "Local Acoustic DSP",
        "Wolves",
        ["Da Tweekaz"],
        bpm=160.0,
        key="8A",
        verification="Duration supported",
        source_family="local_acoustic",
        source_metadata={"analyzer_version": ACOUSTIC_ANALYZER_VERSION},
    )
    assert _acoustic_evidence_is_current(old) is False
    assert _acoustic_evidence_is_current(new) is True
    assert candidate_analyzer_version_is_current(old.source_metadata) is False


# ---------------------------------------------------------------------------------------------
# Parent-folder route rule (separate from full verification)
# ---------------------------------------------------------------------------------------------

def test_parent_route_eligible_with_unresolved_subgenre_and_missing_bpm_key(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "parent")
    _researched(db, "parent", candidates=[_cand(genre=("Hardstyle",), bpm=None, key=None)])

    plan = V.plan_validation(db, cfg)
    record = _by_id(plan)["parent"]
    assert record["fields"]["genre"]["value"] == "Hardstyle"
    assert record["fields"]["subgenre"]["state"] == "missing"
    assert record["fields"]["bpm"]["state"] == "missing"
    assert record["fields"]["key"]["state"] == "missing"
    assert record["parent_route_eligible"] is True
    assert record["parent_route_reason"] == "parent_genre_ready_subgenre_review"
    assert record["parent_route_subgenre_review"] is True
    assert record["verdict"] != V.VERDICT_VERIFIED
    assert plan["summary"]["parent_route"]["eligible"] == 1
    assert plan["summary"]["parent_route"]["subgenre_review_required"] == 1
    assert plan["summary"]["verdicts"]["verified"] == 0


def test_disputed_parent_genre_still_holds_the_route(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "disputed")
    house = _cand(genre=("House",), bpm=150, key="8A")
    hardstyle = _cand(genre=("Hardstyle",), bpm=150, key="8A")
    hardstyle.provider = "SonoVault"
    hardstyle.source_family = "sonovault"
    _researched(db, "disputed", candidates=[house, hardstyle])

    plan = V.plan_validation(db, cfg)
    record = _by_id(plan)["disputed"]
    assert record["parent_route_eligible"] is False
    assert record["parent_route_reason"] == "parent_genre_disputed"
    assert record["verdict"] != V.VERDICT_VERIFIED
    assert plan["summary"]["parent_route"]["eligible"] == 0


# ---------------------------------------------------------------------------------------------
# HDRR lookup classification and effective provider policy
# ---------------------------------------------------------------------------------------------

def _hdrr_item():
    return {
        "title": "Wolves",
        "artists": ["Da Tweekaz"],
        "track_slug": "wolves",
        "raw_genre_slug": "hardstyle",
        "raw_genre_label": "Hardstyle",
        "release_year": 2020,
    }


def test_hdrr_distinguishes_track_hit_artist_only_and_negative_cache():
    provider = HDRRProvider(contact="test@example.com", provider_terms_cleared=True, offline_only=True)
    item = _hdrr_item()
    artist_row = {"artist_slug": "da-tweekaz", "genres_json": "[]", "_inline_items": [item]}
    provider._resolve_and_cache_artist = lambda name: (
        artist_row,
        ProviderCallOutcome(provider="HDRR", status=ProviderStatus.OK, from_cache=True),
    )
    cands, out = provider.search_detailed("Da Tweekaz", "Wolves")
    assert out.lookup_result == "track_exact_hit"
    assert out.lookup_provenance == "cache"
    assert cands and cands[0].source_metadata["lookup_result"] == "track_exact_hit"

    artist_only_row = {"artist_slug": "da-tweekaz", "genres_json": "[]", "_inline_items": []}
    provider._resolve_and_cache_artist = lambda name: (
        artist_only_row,
        ProviderCallOutcome(provider="HDRR", status=ProviderStatus.OK, from_cache=True),
    )
    cands, out = provider.search_detailed("Da Tweekaz", "Wolves")
    assert cands == []
    assert out.lookup_result == "artist_only_no_track_match"

    provider._resolve_and_cache_artist = lambda name: (
        None,
        ProviderCallOutcome(provider="HDRR", status=ProviderStatus.EMPTY, from_cache=True),
    )
    cands, out = provider.search_detailed("Da Tweekaz", "Wolves")
    assert cands == []
    assert out.lookup_result == "negative_cache_hit"


def test_sonovault_effective_policy_never_enables_a_disabled_provider(tmp_path):
    cfg = Config(tmp_path)
    cfg.set("SONOVAULT_API_KEY", "fixture-key")
    cfg.set("SONOVAULT_MODE", "fallback")
    cfg.set("DISABLED_RESEARCH_PROVIDERS", "sonovault")
    cfg.set("PROVIDER_TERMS_CLEARED", "true")
    effective = effective_provider_policy(cfg, "sonovault")
    assert effective["configured"] is True
    assert effective["disabled_by_policy"] is True
    assert effective["fallback_only"] is True
    assert effective["effective_state"] == "disabled_by_policy"
    assert effective["allows_fresh_calls"] is False
    assert effective["cache_evidence_usable"] is False

    cfg2 = Config(tmp_path / "second")
    cfg2.set("SONOVAULT_API_KEY", "fixture-key")
    cfg2.set("SONOVAULT_MODE", "fallback")
    cfg2.set("PROVIDER_TERMS_CLEARED", "true")
    effective2 = effective_provider_policy(cfg2, "sonovault")
    assert effective2["disabled_by_policy"] is False
    assert effective2["fallback_only"] is True
    assert effective2["effective_state"] == "fallback_only"
    assert effective2["allows_fresh_calls"] is True
    assert effective2["fresh_call_scope"] == "fallback_only"


# ---------------------------------------------------------------------------------------------
# Targeted read-only diagnostic and additive exports
# ---------------------------------------------------------------------------------------------

def test_diagnose_selects_exact_ids_only_and_fails_safe(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "dup_a", title="Same Name")
    _track(db, "dup_b", title="Same Name")
    _researched(db, "dup_a")
    _analysis(db, "dup_a")

    before = {
        table: len(_rows(db, f"SELECT * FROM {table}"))
        for table in ("tracks", "candidates", "acoustic_analyses", "validation_runs")
    }

    payload = run_diagnose(cfg, db, file_ids=["dup_a"], quiet=True)
    assert payload["mode"] == "read_only"
    assert payload["network_requests"] == 0
    assert payload["db_mutations"] == 0
    assert payload["selection"]["file_ids"] == ["dup_a"]
    assert [r["file_id"] for r in payload["records"]] == ["dup_a"]
    assert payload["records"][0]["acoustic_evidence"]["currency"] == CURRENCY_CURRENT

    ambiguous = run_diagnose(cfg, db, names=["Da Tweekaz - Same Name.flac"], quiet=True)
    assert ambiguous["mode"] == "error"
    assert any("ambiguous_name" in err for err in ambiguous["errors"])

    unknown = run_diagnose(cfg, db, file_ids=["not_a_real_id"], quiet=True)
    assert unknown["mode"] == "error"

    after = {
        table: len(_rows(db, f"SELECT * FROM {table}"))
        for table in ("tracks", "candidates", "acoustic_analyses", "validation_runs")
    }
    assert after == before


def test_validation_export_is_additive_and_reports_field_actions(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "export")
    _researched(db, "export", candidates=[_cand(genre=("Hardstyle",), bpm=None, key=None)])

    records = V.plan_validation(db, cfg)["records"]
    rows = V.validation_export_rows(records)
    row = rows[0]
    assert {"file_id", "verdict", "genre", "bpm_reason"} <= set(row)
    assert row["acoustic_currency"] == CURRENCY_MISSING
    assert row["bpm_action"] == "acoustic_due"
    assert row["parent_route_eligible"] is True
    assert row["parent_route_reason"] == "parent_genre_ready_subgenre_review"
    assert "hdrr_lookup_result" in row
    for name in ("acoustic_currency", "parent_route_eligible", "genre_action", "key_action"):
        assert name in V.VALIDATION_CSV_FIELDS
    # Exports stay JSON-serialisable and secret-free by construction.
    json.dumps(rows, default=str)
