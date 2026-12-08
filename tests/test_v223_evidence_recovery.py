"""v2.2.3 cached-evidence recovery (requirement 6).

These tests pin the deterministic reuse of evidence the engine already holds:

* stored candidates that were accepted by the resolver but never transferred to the Sheet;
* evidence stranded behind a deferred/repeated research state;
* a local decision that a newer resolver has superseded;
* a stale local-acoustic analysis (reported, never reused);
* a Sheet value with no local evidence (reported, never adopted automatically);
* protected manual values (never promoted or overwritten);
* no invented values, digest tampering refused, idempotent apply and journaling.

Every test uses a temporary SQLite database, local candidates and local Sheet rows. There is no
network, Drive, Sheet or provider call anywhere in this module.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from musicvault.config import Config
from musicvault.core.artist_rules import ensure_default_artist_rules
from musicvault.core.evidence_recovery import (
    CATEGORY_ACCEPTED_NOT_IN_SHEET,
    CATEGORY_DEFERRED_RESEARCH,
    CATEGORY_NO_USABLE_EVIDENCE,
    CATEGORY_PROTECTED_MANUAL,
    CATEGORY_PROVIDER_DISAGREEMENT,
    CATEGORY_REPEATED_BACKLOG,
    CATEGORY_SHEET_VALUE_ABSENT_LOCALLY,
    CATEGORY_STALE_ACOUSTIC,
    EVIDENCE_RECOVERY_VERSION,
    JOURNAL_KIND,
    apply_recovery_plan,
    build_recovery_plan,
    classify_evidence_reuse,
    compute_recovery_plan_sha256,
    get_recovered_metadata,
    recovery_summary,
)
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata

FAMILY_A = "sonovault"
FAMILY_B = "discogs"


def _cfg(tmp_path: Path) -> Config:
    cfg = Config(tmp_path)
    cfg.set("SOURCE_FOLDER_ID", "root_source")
    cfg.set("VAULT_FOLDER_ID", "root_vault")
    cfg.set("SHEET_ID", "sheet_1")
    return cfg


def _db(cfg: Config) -> Database:
    db = Database(cfg.db_path)
    ensure_default_artist_rules(db)
    return db


def _track(
    db: Database,
    fid: str,
    *,
    name: str = "Artist - Track.flac",
    version: str = "v1",
    research_status: str = "success",
    research_attempts: int = 1,
    research_incomplete: bool = False,
    research_deferrals: int = 0,
    research_next_retry_utc: str = "",
    is_live_source: bool = True,
) -> Track:
    track = Track(
        fid,
        name,
        is_live_source=is_live_source,
        metadata=TrackMetadata(
            version=version,
            artist="Artist",
            title="Track",
            duration=180.0,
            identity_origin="embedded",
            identity_confidence="HIGH",
        ),
        research_status=research_status,
        research_version=version,
        research_attempts=research_attempts,
        research_incomplete=research_incomplete,
        research_deferrals=research_deferrals,
        research_next_retry_utc=research_next_retry_utc,
    )
    db.save_track(track)
    return track


def _candidate(
    *,
    provider: str,
    family: str,
    genre: str = "Hardstyle",
    subgenre: str = "",
    bpm: float = 150.0,
    key: str = "11A",
    version: str = "v1",
    verification: str = "Duration supported",
) -> Candidate:
    return Candidate(
        provider=provider,
        title="Track",
        artists=["Artist"],
        duration=180.0,
        bpm=bpm,
        key=key,
        genre=[genre] + ([subgenre] if subgenre else []),
        verification=verification,
        source_family=family,
        content_version=version,
        match_confidence="exact",
        genre_evidence_kind="recording_specific",
    )


def _two_family_candidates(**kwargs) -> list:
    return [
        _candidate(provider="SonoVault", family=FAMILY_A, **kwargs),
        _candidate(provider="Discogs", family=FAMILY_B, **kwargs),
    ]


def _classify(cfg, db, **kwargs):
    return classify_evidence_reuse(db, cfg, **kwargs)


# ---------------------------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------------------------


def test_accepted_evidence_missing_from_the_sheet_is_recoverable(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "f1")
    db.save_candidates("f1", _two_family_candidates())

    report = _classify(cfg, db)
    entries = {(e["field"], e["category"]): e for e in report["entries"]}
    assert ("genre", CATEGORY_ACCEPTED_NOT_IN_SHEET) in entries
    genre = entries[("genre", CATEGORY_ACCEPTED_NOT_IN_SHEET)]
    assert genre["reusable"] is True
    assert genre["cached_value"] == "Hardstyle"
    assert genre["confidence"] in ("HIGH", "MEDIUM")
    assert report["counts"]["reusable_entries"] >= 1
    assert report["read_only"] is True and report["network_requests"] == 0
    assert len(report["evidence_digest"]) == 64


def test_sheet_value_equal_to_accepted_evidence_needs_no_recovery(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "f1")
    db.save_candidates("f1", _two_family_candidates())

    report = _classify(
        cfg,
        db,
        sheet_rows={"f1": {"Genre": "Hardstyle", "BPM": "150", "Key": "11A"}},
    )
    genre_entries = [e for e in report["entries"] if e["field"] == "genre"]
    assert genre_entries == []
    assert report["counts"]["already_in_sheet"] >= 1


def test_deferred_research_evidence_is_reusable_without_a_new_provider_call(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "f1", research_status="pending", research_attempts=1)
    db.save_candidates("f1", _two_family_candidates())

    report = _classify(cfg, db, fields=["genre"])
    entries = [e for e in report["entries"] if e["field"] == "genre"]
    assert len(entries) == 1
    assert entries[0]["category"] == CATEGORY_DEFERRED_RESEARCH
    assert entries[0]["reusable"] is True
    assert CATEGORY_DEFERRED_RESEARCH in entries[0]["secondary_reasons"]
    assert report["research"]["pending"] == 1


def test_repeated_backlog_reentry_is_reported_as_its_primary_reason(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(
        db,
        "f1",
        research_status="partial",
        research_attempts=3,
        research_incomplete=True,
        research_deferrals=2,
    )
    db.save_candidates("f1", _two_family_candidates())

    report = _classify(cfg, db, fields=["genre"])
    entry = next(e for e in report["entries"] if e["field"] == "genre")
    assert entry["category"] == CATEGORY_REPEATED_BACKLOG
    assert entry["reusable"] is True


def test_sheet_value_without_local_evidence_is_never_adopted(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "f1")

    report = _classify(cfg, db, sheet_rows={"f1": {"Key": "8A", "Genre": "Hardstyle"}})
    entries = {e["field"]: e for e in report["entries"]}
    assert entries["key"]["category"] == CATEGORY_SHEET_VALUE_ABSENT_LOCALLY
    assert entries["key"]["reusable"] is False
    assert entries["key"]["cached_value"] == "8A"
    assert "sheet_value_not_locally_supported" in entries["key"]["blocks"]


def test_stale_acoustic_analysis_is_reported_and_not_reused(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "f1")
    db.save_acoustic_analysis(
        {
            "file_id": "f1",
            "content_version": "v1",
            "status": "completed",
            "raw_bpm": 150.0,
            "bpm": 150,
            "bpm_confidence": "HIGH",
            "raw_key": "A minor",
            "key": "8A",
            "key_confidence": "HIGH",
            "analyzer_version": "2.1.0",
        }
    )

    report = _classify(cfg, db, fields=["key"])
    entry = next(e for e in report["entries"] if e["field"] == "key")
    assert entry["category"] == CATEGORY_STALE_ACOUSTIC
    assert entry["reusable"] is False
    assert "stale_acoustic_analysis" in entry["blocks"]

    plan = build_recovery_plan(db, cfg, fields=["key"])
    assert plan["items"] == []
    assert plan["holds"]


def test_protected_manual_value_is_never_promoted_or_overwritten(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "f1")
    db.save_candidates("f1", _two_family_candidates(key="11A"))
    db.set_manual_field_lock("f1", "key", "8A", source="manual", note="operator")

    report = _classify(cfg, db, fields=["key"])
    entry = next(e for e in report["entries"] if e["field"] == "key")
    assert entry["category"] == CATEGORY_PROTECTED_MANUAL
    assert entry["reusable"] is False
    assert report["counts"]["protected_fields"] == 1

    plan = build_recovery_plan(db, cfg, fields=["key"])
    assert plan["items"] == []
    applied = apply_recovery_plan(db, cfg, plan, plan["plan_sha256"])
    assert applied["status"] == "noop_empty_plan"
    with db._get_connection() as conn:
        row = conn.execute(
            "SELECT value FROM field_decisions WHERE file_id='f1' AND field_name='key'"
        ).fetchone()
    assert row is None


def test_conflicting_recording_evidence_is_held_unless_independently_corroborated(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "f1")
    # One family says Hardstyle, another says Hardcore: two distinct parents, no corroboration.
    db.save_candidates(
        "f1",
        [
            _candidate(provider="SonoVault", family=FAMILY_A, genre="Hardstyle", bpm=150.0, key="11A"),
            _candidate(provider="Discogs", family=FAMILY_B, genre="Hardcore", bpm=180.0, key="9A"),
        ],
    )

    report = _classify(cfg, db, fields=["genre"])
    entry = next(e for e in report["entries"] if e["field"] == "genre")
    assert entry["category"] == CATEGORY_PROVIDER_DISAGREEMENT
    assert entry["reusable"] is False
    assert "unresolved_provider_disagreement" in entry["blocks"]


def test_no_evidence_is_never_invented(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "f1")
    report = _classify(cfg, db)
    assert report["counts"]["reusable_entries"] == 0
    entry = report["entries"][0]
    assert entry["category"] == CATEGORY_NO_USABLE_EVIDENCE
    assert entry["cached_value"] == ""
    plan = build_recovery_plan(db, cfg)
    assert plan["items"] == []
    assert plan["counts"]["recoverable_fields"] == 0


# ---------------------------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------------------------


def test_plan_digest_binds_scope_fields_and_every_proposed_value(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "f1")
    db.save_candidates("f1", _two_family_candidates())

    plan = build_recovery_plan(db, cfg, fields=["genre", "bpm"])
    assert plan["mode"] == "metadata_evidence_recovery_plan"
    assert plan["version"] == EVIDENCE_RECOVERY_VERSION
    assert plan["plan_sha256"] == compute_recovery_plan_sha256(plan)
    assert plan["counts"]["tracks_with_recovery"] == 1
    assert plan["projected_recovered_fields"]["genre"] == 1
    assert set(plan["fields"]) == {"genre", "bpm"}
    assert plan["safety"]["provider_requests"] == 0
    assert plan["safety"]["sheet_writes"] == 0
    assert plan["safety"]["cache_deleted"] is False
    assert plan["safety"]["research_status_reset"] is False
    # The Sheet proposal carries before/after values but is never written by this module.
    proposal = next(p for p in plan["sheet_proposals"] if p["field"] == "genre")
    assert proposal["after"] == "Hardstyle"
    assert proposal["before"] == ""

    changed = json.loads(json.dumps(plan))
    changed["items"][0]["fields"]["genre"]["after"] = "Hardcore"
    with pytest.raises(RuntimeError, match="confirm-sha256"):
        apply_recovery_plan(db, cfg, changed, plan["plan_sha256"])


def test_apply_refuses_a_wrong_digest_and_writes_nothing(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "f1")
    db.save_candidates("f1", _two_family_candidates())
    plan = build_recovery_plan(db, cfg, fields=["genre"])

    with pytest.raises(RuntimeError, match="confirm-sha256"):
        apply_recovery_plan(db, cfg, plan, "0" * 64)
    with db._get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM field_decisions").fetchone()[0] == 0


# ---------------------------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------------------------


def test_apply_writes_local_authority_journals_and_is_idempotent(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "f1")
    _track(db, "f2")
    db.save_candidates("f1", _two_family_candidates())
    db.save_candidates("f2", _two_family_candidates(bpm=150.0, key="11A"))
    journal_path = tmp_path / "recovery.json"

    plan = build_recovery_plan(db, cfg, fields=["genre", "bpm", "key"])
    assert plan["counts"]["tracks_with_recovery"] == 2
    result = apply_recovery_plan(
        db, cfg, plan, plan["plan_sha256"], journal_path=journal_path
    )

    assert result["status"] == "applied"
    assert result["recovered_by_field"] == {"genre": 2, "bpm": 2, "key": 2}
    assert result["previously_unavailable_now_usable"] == {"genre": 2, "bpm": 2, "key": 2}
    assert result["manifest_id"] == f"{JOURNAL_KIND}_{plan['plan_sha256'][:12]}"
    assert journal_path.is_file()
    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    assert journal["kind"] == JOURNAL_KIND
    assert journal["plan_sha256"] == plan["plan_sha256"]
    assert journal["status"] == "applied"

    recovered = get_recovered_metadata(db, "f1")
    assert recovered["genre"]["value"] == "Hardstyle"
    assert recovered["bpm"]["value"] == "150"
    assert recovered["key"]["value"] == "11A"
    assert recovered["genre"]["state"] == "ACCEPTED"

    # The track row's research state and embedded tags are untouched.
    track = db.get_track("f1")
    assert track.research_status == "success"
    assert track.metadata.embedded_bpm == ""
    assert track.metadata.embedded_key == ""

    summary = recovery_summary(result)
    assert summary["recovered_fields_total"] == 6
    assert summary["previously_unavailable_now_usable_total"] == 6

    again = apply_recovery_plan(db, cfg, plan, plan["plan_sha256"])
    assert again["status"] == "already_applied"
    assert again["recovered_by_field"] == {"genre": 2, "bpm": 2, "key": 2}
    assert again["already_applied"] == 2


def test_apply_preserves_a_lock_created_after_the_plan_and_reports_partial(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "f1")
    db.save_candidates("f1", _two_family_candidates())
    plan = build_recovery_plan(db, cfg, fields=["key"])
    assert plan["items"]

    # The operator locks the key after the plan was built but before execution.
    db.set_manual_field_lock("f1", "key", "8A", source="manual")

    result = apply_recovery_plan(db, cfg, plan, plan["plan_sha256"])
    assert result["status"] in ("failed", "partial")
    assert result["blocked_protected"][0]["field"] == "key"
    with db._get_connection() as conn:
        row = conn.execute(
            "SELECT value FROM manual_field_locks WHERE file_id='f1' AND field_name='key'"
        ).fetchone()
    assert row["value"] == "8A"
    assert get_recovered_metadata(db, "f1").get("key") is None


def test_apply_resumes_after_an_interrupted_journal(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "f1")
    _track(db, "f2")
    db.save_candidates("f1", _two_family_candidates())
    db.save_candidates("f2", _two_family_candidates())
    plan = build_recovery_plan(db, cfg, fields=["genre"])
    manifest_id = f"{JOURNAL_KIND}_{plan['plan_sha256'][:12]}"

    # Simulate a crash after the first file was journaled and written.
    interrupted = {
        "manifest_id": manifest_id,
        "kind": JOURNAL_KIND,
        "version": EVIDENCE_RECOVERY_VERSION,
        "mode": plan["mode"],
        "plan_sha256": plan["plan_sha256"],
        "scope": plan["scope"],
        "fields": ["genre"],
        "status": "in_progress",
        "items": {"f1": {"file_id": "f1", "state": "applied", "fields": {"genre": {"value": "Hardstyle"}}}},
        "recovered_by_field": {"genre": 1},
        "previously_unavailable_now_usable": {"genre": 1},
    }
    db.save_rollback_manifest(manifest_id, "in_progress", interrupted)

    result = apply_recovery_plan(db, cfg, plan, plan["plan_sha256"])
    assert result["status"] == "applied"
    assert result["already_applied"] == 1
    assert result["recovered_by_field"] == {"genre": 2}

    journal = db.get_rollback_manifest(manifest_id)
    assert journal["items"]["f2"]["state"] == "applied"
    assert journal["status"] == "applied"


def test_a_superseded_local_decision_is_reported_as_stale_resolver(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "f1")
    db.save_candidates("f1", _two_family_candidates(genre="Hardstyle"))
    with db._get_connection() as conn:
        conn.execute(
            "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES ('f1', 'genre', 'Hardcore', 'MEDIUM', 'MEDIUM_PROVISIONAL', 'older resolver', '2026-01-01T00:00:00Z')"
        )

    report = _classify(cfg, db, fields=["genre"])
    entry = next(e for e in report["entries"] if e["field"] == "genre")
    assert entry["category"] == "stale_resolver_decision"
    assert entry["local_value"] == "Hardcore"
    assert entry["cached_value"] == "Hardstyle"
    assert entry["reusable"] is True


def test_the_same_evidence_produces_the_same_plan_digest(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "f1")
    db.save_candidates("f1", _two_family_candidates())

    first = build_recovery_plan(db, cfg, fields=["genre", "bpm", "key"])
    second = build_recovery_plan(db, cfg, fields=["genre", "bpm", "key"])
    assert first["plan_sha256"] == second["plan_sha256"]
    assert first["items"] == second["items"]
    assert first["generated_utc"] != "" and second["generated_utc"] != ""
