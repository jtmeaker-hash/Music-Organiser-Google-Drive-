"""v2.0.9 full-library validation tests (isolated fixture databases, zero network calls).

Covers the acceptance matrix for the shared pipeline: both authorized roots, legacy/manual tracks
that are not self-verifying, evidence reuse and version invalidation, distinct terminal statuses,
identity by stable Drive ID, read-only dry-run, bounded/resumable execution, additive schema and
secret-safe exports. Every test uses fixture tracks; nothing here is live validation.
"""
import hashlib
import json

import pytest

from musicvault.cli.formatting import export_safe_json
from musicvault.config import Config
from musicvault.core import validation as V
from musicvault.core.artist_rules import ensure_default_artist_rules
from musicvault.db import SCHEMA_VERSION, Database
from musicvault.models import Candidate, Track, TrackMetadata

# --------------------------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------------------------


def _cfg(tmp_path):
    cfg = Config(tmp_path)
    cfg.set("SOURCE_FOLDER_ID", "root_source")
    cfg.set("VAULT_FOLDER_ID", "root_vault")
    return cfg


def _db(cfg):
    db = Database(cfg.db_path)
    ensure_default_artist_rules(db)
    return db


def _sql(db, sql, params=()):
    with db._get_connection() as conn, conn:
        conn.execute(sql, params)


def _rows(db, sql, params=()):
    with db._get_connection() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _member(db, fid, role, root="root_source", parent="folder_1", ambiguous=0):
    with db._get_connection() as conn, conn:
        conn.execute(
            """
            INSERT INTO root_membership(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous)
            VALUES (?, ?, ?, ?, ?, 1, ?)
            ON CONFLICT(role, root_id, file_id) DO UPDATE SET
                parent_id=excluded.parent_id, ambiguous=excluded.ambiguous
            """,
            (role, root, fid, parent, json.dumps([parent, "file.flac"]), int(ambiguous)),
        )


def _track(
    db,
    fid,
    *,
    name=None,
    artist="Act of Rage",
    title="Living Fast",
    version="v1",
    live=False,
    quarantined=False,
    record_origin=None,
    embedded=None,
):
    embedded = embedded or {}
    db.save_track(
        Track(
            fid,
            name or f"{artist} - {title}.flac",
            is_live_source=live,
            quarantined=quarantined,
            quarantine_reason="test quarantine" if quarantined else "",
            metadata=TrackMetadata(
                version=version,
                artist=artist,
                title=title,
                duration=200.0,
                embedded_genre=embedded.get("genre", ""),
                embedded_bpm=embedded.get("bpm", ""),
                embedded_key=embedded.get("key", ""),
                identity_origin="embedded",
                identity_confidence="verified_embedded",
            ),
        )
    )
    if record_origin:
        _sql(db, "UPDATE tracks SET record_origin=? WHERE file_id=?", (record_origin, fid))


def _hydrated(db, fid, version="v1", status="success", method="embedded_ranged", attempts=1):
    _sql(
        db,
        "UPDATE tracks SET hydration_status=?, hydration_version=?, hydration_method=?, hydration_attempts=? WHERE file_id=?",
        (status, version, method, attempts, fid),
    )


def _cand(genre=("Euphoric Hardstyle",), bpm=160.0, key="8A", provider="MusicBrainz", family="musicbrainz"):
    return Candidate(
        provider,
        "Living Fast",
        ["Act of Rage"],
        duration=200.0,
        bpm=bpm,
        key=key,
        genre=list(genre),
        verification="Duration supported",
        source_family=family,
    )


def _researched(db, fid, candidates=None, status="success", version="v1", times=1):
    cands = [_cand()] if candidates is None else list(candidates)
    for _ in range(times):
        db.update_research_result(fid, status, version, candidates=cands, provider_calls={})


def _analysis(db, fid, version="v1", status="completed", bpm=160, key="8A", analyzer_version=None):
    from musicvault.core.acoustic import ACOUSTIC_ANALYZER_VERSION

    db.save_acoustic_analysis(
        {
            "file_id": fid,
            "content_version": version,
            "status": status,
            "bpm": bpm,
            "bpm_confidence": "HIGH" if status == "completed" else "LOW",
            "key": key,
            "key_confidence": "HIGH" if status == "completed" else "LOW",
            "analyzer_version": analyzer_version or ACOUSTIC_ANALYZER_VERSION,
        }
    )


def _by_id(plan):
    return {r["file_id"]: r for r in plan["records"]}


# --------------------------------------------------------------------------------------------
# (a) both roots in scope, source-only research unchanged, totals reconciled
# --------------------------------------------------------------------------------------------


def test_library_scope_covers_both_roots_with_reconciled_buckets(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)

    _track(db, "src1", live=True)
    _member(db, "src1", "source")
    _hydrated(db, "src1")
    _researched(db, "src1")

    _track(db, "vault1", artist="Headhunterz", title="Dragonborn")
    _member(db, "vault1", "destination")

    _track(db, "both1", live=True, artist="Da Tweekaz", title="Jägermeister")
    _member(db, "both1", "source")
    _member(db, "both1", "destination")

    _track(db, "quar1", live=True, quarantined=True)
    _member(db, "quar1", "source")

    _track(db, "stale1", artist="Brennan Heart", title="Imaginary")
    _member(db, "stale1", "destination", root="root_no_longer_authorized")

    _track(db, "unmapped1", artist="Wildstylez", title="Lose My Mind")

    library = V.plan_validation(db, cfg, scope="library")
    summary = library["summary"]

    assert summary["inventory"]["stored_records"] == 6
    assert summary["location"] == {
        # Location is independent of quarantine: quar1 is still a source member.
        "source_only": 2,
        "destination_only": 1,
        "both": 1,
        "unmapped": 1,
        "stale_root": 1,
    }
    assert summary["scope_states"] == {
        "included": 3,
        "excluded_quarantined": 1,
        "excluded_stale": 0,
        "excluded_unmapped": 1,
        "excluded_stale_root": 1,
    }
    assert summary["reconciles"] is True
    assert sum(summary["verdicts"].values()) == summary["records_in_scope"] == 6

    records = _by_id(library)
    assert records["quar1"]["verdict"] == V.VERDICT_EXCLUDED
    assert records["quar1"]["scope_state"] == V.SCOPE_QUARANTINED
    assert records["stale1"]["verdict"] == V.VERDICT_EXCLUDED
    assert records["unmapped1"]["verdict"] == V.VERDICT_EXCLUDED
    # A quarantined/stale/unmapped record is never counted as complete or verified.
    assert records["quar1"]["pending_stage"] == ""
    assert summary["verdicts"]["verified"] == 1
    assert summary["verdicts"]["pending"] == 2  # vault1 + both1 genuinely need research
    assert summary["verdicts"]["excluded"] == 3
    assert summary["included_records"] == 3

    source_scope = V.plan_validation(db, cfg, scope="source")["summary"]
    vault_scope = V.plan_validation(db, cfg, scope="vault")["summary"]
    assert source_scope["records_in_scope"] == 3  # src1 + both1 in scope, quar1 by location
    assert vault_scope["records_in_scope"] == 2  # vault1 + both1; stale-root membership is reported, not assumed
    assert vault_scope["scope_states"]["excluded_stale_root"] == 1
    assert set(source_scope["verdicts"]) == set(V.VERDICT_ORDER)
    assert set(vault_scope["verdicts"]) == set(V.VERDICT_ORDER)

    # Original source-only research scope must be unchanged by the library feature.
    research = db.research_scope_report()
    assert research["live_source_records"] == 2
    assert research["buckets"].get("destination_only_not_research_scope") == 2  # vault1 + stale1
    assert research["buckets"].get("live_source_eligible_due") == 1  # both1 remains source research work
    assert research["reconciles"] is True


# --------------------------------------------------------------------------------------------
# (b) a populated legacy Vault track is not verified by its own values
# --------------------------------------------------------------------------------------------


def test_legacy_vault_track_is_queued_and_validated_with_the_same_policy(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)

    # Manually populated destination record: tags/folder look complete but were never engine validated.
    _track(db, "legacy", embedded={"genre": "Hardstyle", "bpm": "160", "key": "8A"})
    _member(db, "legacy", "destination")

    plan = V.plan_validation(db, cfg, scope="vault")
    record = _by_id(plan)["legacy"]
    assert record["verdict"] == V.VERDICT_PENDING
    assert record["pending_stage"] == V.STAGE_RESEARCH
    assert record["legacy_fields_present"] is True
    assert record["engine_evidence_origin"] == "no_engine_evidence"
    assert all(record["fields"][name]["state"] == "missing" for name in ("genre", "subgenre", "key", "bpm"))
    assert record["core_fields_ready"] is False

    seen = []

    def fake_research(tracks):
        seen.extend(t.file_id for t in tracks)
        for t in tracks:
            _hydrated(db, t.file_id)
            _researched(db, t.file_id)
        return {"attempted": len(tracks)}

    result = V.run_validation(
        cfg,
        db,
        scope="vault",
        limit=10,
        drive=object(),
        stage_runners={V.STAGE_RESEARCH: fake_research},
    )
    assert seen == ["legacy"]
    assert result["stages"][V.STAGE_HYDRATION]["skipped"] == "no_track_needs_stage"
    after = result["records"][0]
    assert after["verdict"] == V.VERDICT_VERIFIED
    assert after["fields"]["bpm"]["value"] == "160"
    assert after["fields"]["bpm"]["provenance"] == "engine_recording_supported"

    # An equivalent source track reaches the same verdict through the same resolver.
    _track(db, "src_equiv", live=True)
    _member(db, "src_equiv", "source")
    _hydrated(db, "src_equiv")
    _researched(db, "src_equiv")
    src_record = _by_id(V.plan_validation(db, cfg, scope="source"))["src_equiv"]
    assert (src_record["verdict"], src_record["readiness_reasons"]) == (
        after["verdict"],
        after["readiness_reasons"],
    )


# --------------------------------------------------------------------------------------------
# (c) evidence reuse, and identity/version change invalidates it
# --------------------------------------------------------------------------------------------


def test_validated_track_is_retained_without_extra_stage_calls_and_version_change_requeues(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "src1", live=True)
    _member(db, "src1", "source")
    _hydrated(db, "src1")
    _researched(db, "src1")

    calls = []

    def recorder(stage):
        def _run(tracks):
            calls.append((stage, [t.file_id for t in tracks]))
            return {"attempted": len(tracks)}

        return _run

    result = V.run_validation(
        cfg,
        db,
        scope="library",
        limit=10,
        drive=object(),
        stage_runners={stage: recorder(stage) for stage in V.STAGE_ORDER},
    )
    assert calls == []
    assert result["batch"]["selected"] == 0
    assert _by_id(V.plan_validation(db, cfg))["src1"]["verdict"] == V.VERDICT_VERIFIED

    _sql(db, "UPDATE tracks SET version='v2' WHERE file_id='src1'")
    record = _by_id(V.plan_validation(db, cfg))["src1"]
    assert record["verdict"] == V.VERDICT_PENDING
    assert record["stages"]["research"]["reason"] == "version_changed"
    assert record["pending_stage"] == V.STAGE_RESEARCH


# --------------------------------------------------------------------------------------------
# (d) terminal and review statuses stay distinct and never become verified
# --------------------------------------------------------------------------------------------


def test_missing_conflicting_and_terminal_states_are_distinct(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)

    # Research complete, genre only: BPM/key and subgenre still need first-party acoustic evidence.
    _track(db, "missing_bpm", live=True, artist="Sound Rush", title="Take Me")
    _member(db, "missing_bpm", "source")
    _hydrated(db, "missing_bpm")
    _researched(db, "missing_bpm", candidates=[_cand(bpm=None, key=None, genre=("Euphoric Hardstyle",))])

    # Terminal no match must not be reported as pending completion.
    _track(db, "no_match", live=True, artist="Unknown Artist", title="Unknown Track")
    _member(db, "no_match", "source")
    _hydrated(db, "no_match")
    _researched(db, "no_match", candidates=[], status="no_match")

    # Contradictory recording-supported subgenres with BPM/key already corroborated.
    _track(db, "conflict", live=True, artist="Sub Zero Project", title="The Project")
    _member(db, "conflict", "source")
    _hydrated(db, "conflict")
    _researched(
        db,
        "conflict",
        candidates=[
            _cand(genre=("Euphoric Hardstyle",)),
            _cand(genre=("Rawstyle",), provider="SonoVault", family="sonovault"),
        ],
    )

    # Retry cap reached: held, not silently reset.
    _track(db, "exhausted", live=True, artist="D-Block & S-te-Fan", title="Ghost Stories")
    _member(db, "exhausted", "source")
    _hydrated(db, "exhausted")
    _researched(db, "exhausted", candidates=[], status="retryable_failure", times=3)

    # Provider block.
    _track(db, "blocked", live=True, artist="Phuture Noize", title="Black Mirror Society")
    _member(db, "blocked", "source")
    _hydrated(db, "blocked")
    _researched(db, "blocked", candidates=[], status="unresolved")

    # Research returned nothing usable and acoustic evidence is already current for this version.
    _track(db, "insufficient", live=True, artist="Ran-D", title="Hurricane")
    _member(db, "insufficient", "source")
    _hydrated(db, "insufficient")
    _researched(db, "insufficient", candidates=[])
    _analysis(db, "insufficient")

    records = _by_id(V.plan_validation(db, cfg, scope="library"))
    assert (records["missing_bpm"]["verdict"], records["missing_bpm"]["pending_stage"]) == (
        V.VERDICT_PENDING,
        V.STAGE_ACOUSTIC,
    )
    # A terminal no_match does not starve eligible audio work: BPM/key may still be recovered.
    assert (records["no_match"]["verdict"], records["no_match"]["pending_stage"]) == (
        V.VERDICT_PENDING,
        V.STAGE_ACOUSTIC,
    )
    assert records["conflict"]["verdict"] == V.VERDICT_HELD
    assert records["conflict"]["verdict_reason"] == "conflict:subgenre"
    assert (records["exhausted"]["verdict"], records["exhausted"]["verdict_reason"]) == (
        V.VERDICT_HELD,
        "research_retry_limit",
    )
    assert (records["blocked"]["verdict"], records["blocked"]["verdict_reason"]) == (
        V.VERDICT_HELD,
        "research_provider_blocked",
    )
    assert (records["insufficient"]["verdict"], records["insufficient"]["verdict_reason"]) == (
        V.VERDICT_HELD,
        "acoustic_evidence_insufficient_no_retry",
    )
    assert all(r["verdict"] != V.VERDICT_VERIFIED for r in records.values())
    # Two tracks may legitimately share one runnable acoustic stage; terminal/block states stay distinct.
    assert records["missing_bpm"]["pending_stage"] == records["no_match"]["pending_stage"] == V.STAGE_ACOUSTIC
    assert {records[k]["verdict_reason"] for k in ("conflict", "exhausted", "blocked", "insufficient")} == {
        "conflict:subgenre",
        "research_retry_limit",
        "research_provider_blocked",
        "acoustic_evidence_insufficient_no_retry",
    }

    # No routing side effects: membership is untouched by planning, and low-confidence values are
    # never promoted to a ready state.
    membership_before = _rows(db, "SELECT * FROM root_membership ORDER BY file_id")
    V.plan_validation(db, cfg, scope="library")
    assert _rows(db, "SELECT * FROM root_membership ORDER BY file_id") == membership_before
    assert records["conflict"]["core_fields_ready"] is False
    assert records["missing_bpm"]["core_fields_ready"] is False


# --------------------------------------------------------------------------------------------
# (e) stable IDs, existing placement, ambiguity never authorizes a move
# --------------------------------------------------------------------------------------------


def test_identical_filenames_are_distinct_and_placement_is_never_changed(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    for fid, title, role in (
        ("id_source", "One", "source"),
        ("id_vault", "Two", "destination"),
        ("id_ambiguous", "Three", "destination"),
    ):
        _track(db, fid, name="Same Name.flac", artist="Coone", title=title)
        _member(db, fid, role, parent=("vault_live_house" if role == "destination" else "source_1"))
    _member(db, "id_ambiguous", "destination", parent="vault_hardstyle", ambiguous=1)
    for fid in ("id_source", "id_vault", "id_ambiguous"):
        _hydrated(db, fid)
        _researched(db, fid)

    plan = V.plan_validation(db, cfg, scope="library")
    records = _by_id(plan)
    assert len(records) == 3
    assert records["id_vault"]["location"] == V.LOCATION_DESTINATION
    assert records["id_ambiguous"]["location_ambiguous"] is True
    assert records["id_ambiguous"]["current_parent_id"] == "vault_hardstyle"
    assert all(r["verdict"] == V.VERDICT_VERIFIED for r in records.values())

    membership_before = _rows(db, "SELECT * FROM root_membership ORDER BY file_id, role")
    exports = V.validation_export_rows(plan["records"], verbose=True)
    assert {row["file_id"] for row in exports} == {"id_source", "id_vault", "id_ambiguous"}
    # No validation path proposes or performs a move/correction.
    assert all(row["proposed_destination"] == "" for row in exports)
    assert _rows(db, "SELECT * FROM root_membership ORDER BY file_id, role") == membership_before


# --------------------------------------------------------------------------------------------
# (f) read-only dry-run, bounded execution, interruption/resume, idempotent re-run
# --------------------------------------------------------------------------------------------


def test_dry_run_plan_is_strictly_read_only(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "legacy", embedded={"genre": "Hardstyle"})
    _member(db, "legacy", "destination")

    before = {
        "tracks": _rows(db, "SELECT file_id, research_attempts, research_status, hydration_status FROM tracks"),
        "membership": _rows(db, "SELECT * FROM root_membership ORDER BY file_id"),
        "candidates": _rows(db, "SELECT * FROM candidates ORDER BY id"),
        "validation_runs": _rows(db, "SELECT * FROM validation_runs"),
        "validation_work": _rows(db, "SELECT * FROM validation_work"),
    }

    def boom(_tracks):
        raise AssertionError("dry run must never execute a stage")

    result = V.run_validation(
        cfg,
        db,
        scope="library",
        limit=10,
        dry_run=True,
        stage_runners={stage: boom for stage in V.STAGE_ORDER},
    )
    assert result["mode"] == "dry_run"
    assert result["run_id"] is None
    assert result["batch"]["selected"] == 1
    assert result["records"][0]["pending_stage"] == V.STAGE_RESEARCH

    after = {
        "tracks": _rows(db, "SELECT file_id, research_attempts, research_status, hydration_status FROM tracks"),
        "membership": _rows(db, "SELECT * FROM root_membership ORDER BY file_id"),
        "candidates": _rows(db, "SELECT * FROM candidates ORDER BY id"),
        "validation_runs": _rows(db, "SELECT * FROM validation_runs"),
        "validation_work": _rows(db, "SELECT * FROM validation_work"),
    }
    assert after == before


def test_bounded_execution_interruption_and_resume(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    for fid in ("a_track", "b_track"):
        _track(db, fid, live=True, artist="Artist", title=fid)
        _member(db, fid, "source")
    _hydrated(db, "a_track")
    _hydrated(db, "b_track")

    calls = []

    def bounded_research(tracks):
        calls.append([t.file_id for t in tracks])
        for t in tracks:
            _researched(db, t.file_id)
        return {"attempted": len(tracks)}

    result = V.run_validation(
        cfg,
        db,
        scope="source",
        limit=1,
        drive=object(),
        stage_runners={V.STAGE_RESEARCH: bounded_research},
    )
    assert result["batch"]["selected"] == 1
    assert calls == [["a_track"]]
    work = db.get_validation_work(result["run_id"])
    assert {row["file_id"] for row in work} == {"a_track"}
    assert result["records"][0]["verdict"] == V.VERDICT_VERIFIED
    # The unselected track is untouched and still pending.
    assert _by_id(V.plan_validation(db, cfg, scope="source"))["b_track"]["verdict"] == V.VERDICT_PENDING

    def interrupting(_tracks):
        raise KeyboardInterrupt

    first = V.run_validation(
        cfg,
        db,
        scope="source",
        limit=10,
        drive=object(),
        stage_runners={V.STAGE_RESEARCH: interrupting},
    )
    assert first["interrupted"] is True
    assert first["run_id"] is not None
    assert db.get_validation_run(first["run_id"])["status"] == "interrupted"
    assert any(row["status"] == "interrupted" for row in db.get_validation_work(first["run_id"]))

    resumed = V.run_validation(
        cfg,
        db,
        scope="source",
        limit=10,
        resume=True,
        drive=object(),
        stage_runners={V.STAGE_RESEARCH: bounded_research},
    )
    assert resumed["run_id"] == first["run_id"]
    assert _by_id(V.plan_validation(db, cfg, scope="source"))["b_track"]["verdict"] == V.VERDICT_VERIFIED

    attempts = {row["file_id"]: row["research_attempts"] for row in _rows(db, "SELECT file_id, research_attempts FROM tracks")}
    repeat = V.run_validation(
        cfg,
        db,
        scope="source",
        limit=10,
        drive=object(),
        stage_runners={V.STAGE_RESEARCH: bounded_research},
    )
    assert repeat["batch"]["selected"] == 0
    assert all(not stage.get("selected") for stage in repeat["stages"].values())
    assert {
        row["file_id"]: row["research_attempts"] for row in _rows(db, "SELECT file_id, research_attempts FROM tracks")
    } == attempts


# --------------------------------------------------------------------------------------------
# (g) additive tables without a schema-version bump (code-only rollback compatible)
# --------------------------------------------------------------------------------------------


def test_validation_tables_are_additive_and_do_not_bump_the_schema_version(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    assert SCHEMA_VERSION == 3
    assert db.get_schema_version() == 3

    _sql(db, "DROP TABLE validation_work")
    _sql(db, "DROP TABLE validation_runs")
    tables = {row["name"] for row in _rows(db, "SELECT name FROM sqlite_master WHERE type='table'")}
    assert "validation_runs" not in tables

    # Planning is read-only and must not create tables just to answer.
    V.plan_validation(db, cfg, scope="library")
    tables = {row["name"] for row in _rows(db, "SELECT name FROM sqlite_master WHERE type='table'")}
    assert "validation_runs" not in tables

    # Execution ensures the additive tables idempotently and keeps schema version 3, so a previous
    # build can still open the database (it simply ignores the new tables).
    run_id = db.start_validation_run(scope="library", mode="applied_checkpointed")
    assert run_id > 0
    assert db.get_schema_version() == 3
    db.save_validation_work(run_id, [("fid", "research", "ran", {"attempted": 1})])
    db.finish_validation_run(run_id, status="completed", summary={"verdicts": {"verified": 0}})
    saved = db.get_validation_run(run_id)
    assert saved["status"] == "completed"
    assert saved["summary"]["verdicts"] == {"verified": 0}
    assert db.get_validation_work(run_id)[0]["stage"] == "research"


# --------------------------------------------------------------------------------------------
# (h) deferrals are not attempts, and exports never disclose secrets
# --------------------------------------------------------------------------------------------


def test_deferred_stage_is_not_counted_as_verified_and_exports_redact_secrets(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    secret = "SONOVAULT-SECRET-TOKEN-9911"
    _track(db, "deferred", live=True, name=f"Artist - Track {secret}.flac")
    _member(db, "deferred", "source")
    _hydrated(db, "deferred")

    def deferring(tracks):
        for t in tracks:
            db.record_research_deferral(t.file_id, "", reason="provider cooling down")
        return {
            "attempted": 0,
            "attempts_consumed": 0,
            "attempted_with_deferral": 0,
            "deferred_without_attempt": len(tracks),
            "deferred_reason_counts": {"provider_cooldown": len(tracks)},
        }

    result = V.run_validation(
        cfg,
        db,
        scope="source",
        limit=5,
        drive=object(),
        stage_runners={V.STAGE_RESEARCH: deferring},
    )
    assert result["stages"][V.STAGE_RESEARCH]["deferred_without_attempt"] == 1
    record = result["records"][0]
    assert record["verdict"] == V.VERDICT_PENDING
    assert record["research_attempts"] == 0
    assert record["research_deferrals"] == 1

    out = tmp_path / "validation.json"
    export_safe_json(
        out,
        {"schema": "v2.1.0_full_library_validation", "records": result["records"]},
        [secret],
    )
    text = out.read_text(encoding="utf-8")
    assert secret not in text
    assert "[REDACTED]" in text or "REDACTED" in text


def test_research_status_library_scope_is_read_only_and_includes_validation(tmp_path, capsys):
    from musicvault.cli.commands import run_research_status

    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "legacy", embedded={"genre": "Hardstyle"})
    _member(db, "legacy", "destination")

    before = _rows(db, "SELECT file_id, research_attempts, research_status FROM tracks")
    payload = run_research_status(cfg, db, scope="library", samples=2)
    out = capsys.readouterr().out

    assert payload["requested_scope"] == "library"
    assert payload["validation"]["verdicts"]["pending"] == 1
    assert payload["validation_records"][0]["file_id"] == "legacy"
    assert "Whole-library independent validation" in out
    assert "legacy/manual values are not verification" in out
    assert _rows(db, "SELECT file_id, research_attempts, research_status FROM tracks") == before
    assert _rows(db, "SELECT * FROM validation_work") == []

    source_payload = run_research_status(cfg, db, scope="source", samples=0)
    assert source_payload["requested_scope"] == "source"
    assert "validation" not in source_payload


# --------------------------------------------------------------------------------------------
# Mixed-root fixture pilot composition (the exact case shown in the handover outputs)
# --------------------------------------------------------------------------------------------


def test_mixed_root_pilot_reconciles_manual_validated_missing_conflict_and_quarantine(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)

    # Manual/legacy populated Vault record.
    _track(db, "pilot_manual", artist="Headhunterz", title="Dragonborn", embedded={"genre": "Hardstyle", "bpm": "150", "key": "8A"})
    _member(db, "pilot_manual", "destination")

    # Previously engine-validated source record.
    _track(db, "pilot_validated", live=True, artist="Act of Rage", title="Living Fast")
    _member(db, "pilot_validated", "source")
    _hydrated(db, "pilot_validated")
    _researched(db, "pilot_validated")

    # Missing BPM/key.
    _track(db, "pilot_missing", live=True, artist="Sound Rush", title="Take Me")
    _member(db, "pilot_missing", "source")
    _hydrated(db, "pilot_missing")
    _researched(db, "pilot_missing", candidates=[_cand(bpm=None, key=None, genre=("Euphoric Hardstyle",))])

    # Conflicting subgenre.
    _track(db, "pilot_conflict", live=True, artist="Sub Zero Project", title="The Project")
    _member(db, "pilot_conflict", "source")
    _hydrated(db, "pilot_conflict")
    _researched(
        db,
        "pilot_conflict",
        candidates=[
            _cand(genre=("Euphoric Hardstyle",)),
            _cand(genre=("Rawstyle",), provider="SonoVault", family="sonovault"),
        ],
    )

    # Quarantined source record.
    _track(db, "pilot_quarantine", live=True, quarantined=True)
    _member(db, "pilot_quarantine", "source")

    summary = V.plan_validation(db, cfg, scope="library")["summary"]
    assert summary["reconciles"] is True
    assert summary["verdicts"] == {
        "verified": 1,
        "review_partial": 0,
        "held_review": 1,
        "pending": 2,
        "excluded": 1,
    }
    assert summary["inventory"]["unique_library_file_ids"] == 5
    assert summary["location"]["source_only"] == 4
    assert summary["location"]["destination_only"] == 1
    assert summary["pending_stages"]["research"] == 1
    assert summary["pending_stages"]["acoustic"] == 1
