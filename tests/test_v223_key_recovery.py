"""v2.2.3 key-hold attribution and key-only cached-evidence recovery.

Every fixture is local: no Google client, no provider call, no network and no audio analysis. The
suite pins the four production hold causes separately (missing evidence, stale acoustic evidence,
terms-held candidates, manual protection), the 24-value Camelot contract, and the rule that a key
recovery never rewrites a validated BPM.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from musicvault.config import Config
from musicvault.core.acoustic import ACOUSTIC_ANALYZER_VERSION
from musicvault.core.camelot import (
    CAMELOT_DROPDOWN_VALUES,
    CAMELOT_KEYS,
    camelot_to_musical,
    canonical_camelot,
)
from musicvault.core.key_recovery_audit import (
    CATEGORY_DISAGREEMENT,
    CATEGORY_IDENTITY,
    CATEGORY_LOW_ACOUSTIC,
    CATEGORY_MANUAL,
    CATEGORY_MISSING,
    CATEGORY_RESOLVED,
    CATEGORY_RETENTION,
    CATEGORY_STALE_ACOUSTIC,
    KEY_ONLY_PLAN_MODE,
    apply_key_only_recovery,
    classify_key_holds,
    plan_key_only_recovery,
)
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata

SOURCE_ROOT = "root_source"
VAULT_ROOT = "root_vault"


# ---------------------------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------------------------


def _cfg(tmp_path: Path, *, apply: bool = False) -> Config:
    cfg = Config(tmp_path)
    cfg.set("SOURCE_FOLDER_ID", SOURCE_ROOT)
    cfg.set("VAULT_FOLDER_ID", VAULT_ROOT)
    if apply:
        cfg.set("DRY_RUN", "false")
        cfg.set("KEY_RECOVERY_APPLY_ENABLED", "true")
    return cfg


def _db(cfg: Config) -> Database:
    return Database(cfg.db_path)


def _member(db: Database, fid: str, role: str = "source", root: str = SOURCE_ROOT) -> None:
    with db._get_connection() as conn, conn:
        conn.execute(
            """
            INSERT INTO root_membership(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous)
            VALUES (?, ?, ?, 'folder_1', '["folder_1"]', 1, 0)
            ON CONFLICT(role, root_id, file_id) DO NOTHING
            """,
            (role, root, fid),
        )


def _track(
    db: Database,
    fid: str,
    *,
    title: str = "Wolves",
    artist: str = "Da Tweekaz",
    version: str = "v1",
    embedded_key: str = "",
    role: str = "source",
) -> None:
    db.save_track(
        Track(
            fid,
            f"{artist} - {title}.flac",
            is_live_source=role == "source",
            metadata=TrackMetadata(
                version=version,
                artist=artist,
                title=title,
                duration=200.0,
                embedded_key=embedded_key,
                identity_origin="embedded",
                identity_confidence="verified_embedded",
            ),
        )
    )
    _member(db, fid, role=role, root=SOURCE_ROOT if role == "source" else VAULT_ROOT)
    with db._get_connection() as conn, conn:
        conn.execute(
            "UPDATE tracks SET hydration_status='success', hydration_version=?, "
            "hydration_method='embedded_ranged', hydration_attempts=1 WHERE file_id=?",
            (version, fid),
        )


def _candidate(
    *,
    key: str = "9A",
    family: str = "getsongbpm",
    provider: str = "GetSongBPM",
    verification: str = "ISRC supported",
    confidence: str = "HIGH",
    version: str = "v1",
) -> Candidate:
    return Candidate(
        provider,
        "Wolves",
        ["Da Tweekaz"],
        duration=200.0,
        key=key,
        genre=["Hardstyle"],
        verification=verification,
        source_family=family,
        content_version=version,
        source_metadata={"key_confidence": confidence},
    )


def _researched(db: Database, fid: str, candidates, *, version: str = "v1") -> None:
    db.update_research_result(
        fid,
        "success",
        version,
        candidates=list(candidates),
        provider_calls={"_meta": {"lookup_complete": True}},
    )


def _analysis(
    db: Database,
    fid: str,
    *,
    version: str = "v1",
    bpm: int | None = 150,
    bpm_confidence: str = "HIGH",
    key: str = "",
    key_confidence: str = "LOW",
    analyzer_version: str = ACOUSTIC_ANALYZER_VERSION,
    status: str = "completed",
) -> None:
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


def _decision(db: Database, fid: str, field: str = "key") -> dict:
    with db._get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM field_decisions WHERE file_id = ? AND field_name = ?",
            (fid, field),
        ).fetchone()
        return dict(row) if row else {}


def _hold(report: dict, fid: str) -> dict:
    for hold in report["holds"]:
        if hold["file_id"] == fid:
            return hold
    raise AssertionError(f"{fid} is missing from the report")


def _plan_ids(plan: dict) -> list:
    return [item["file_id"] for item in plan["items"]]


# ---------------------------------------------------------------------------------------------
# 24-value Camelot contract
# ---------------------------------------------------------------------------------------------


def test_all_24_camelot_values_round_trip_and_convert():
    assert CAMELOT_DROPDOWN_VALUES == list(CAMELOT_KEYS)
    assert len(CAMELOT_DROPDOWN_VALUES) == 24
    for key in CAMELOT_KEYS:
        musical = camelot_to_musical(key)
        assert musical, key
        assert canonical_camelot(musical) == key
        assert canonical_camelot(key.lower()) == key


def test_camelot_major_minor_conversion_is_correct():
    # 8A is A minor; 8B is C major (the relative major of A minor).
    assert camelot_to_musical("8A") == "A minor"
    assert camelot_to_musical("8B") == "C major"
    assert canonical_camelot("A minor") == "8A"
    assert canonical_camelot("C major") == "8B"
    # An invalid value is never guessed into a key.
    assert canonical_camelot("H minor") == ""


# ---------------------------------------------------------------------------------------------
# Hold attribution
# ---------------------------------------------------------------------------------------------


def test_stale_acoustic_key_is_attributed_not_applied(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "f1")
    # A 2.0.7 analyzer predates the v2.2.0 key path, so its key is historical evidence only.
    _analysis(db, "f1", key="8A", key_confidence="HIGH", analyzer_version="2.0.7")

    report = classify_key_holds(db, cfg)
    hold = _hold(report, "f1")
    assert hold["category"] == CATEGORY_STALE_ACOUSTIC
    assert hold["reusable"] is None
    assert hold["next_action"] == "targeted_key_reanalysis"
    assert hold["acoustic"]["stale_for_key"] is True
    assert hold["acoustic"]["bpm_analyzer_current"] is True
    assert report["counts"][CATEGORY_STALE_ACOUSTIC] == 1
    assert report["requires_targeted_reanalysis"] == 1
    assert _plan_ids(plan_key_only_recovery(db, cfg)) == []


def test_provider_terms_hold_is_separate_from_metadata_confidence(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "f1")
    _researched(
        db,
        "f1",
        [_candidate(key="9A", family="sonovault", provider="SonoVault", confidence="HIGH")],
    )

    report = classify_key_holds(db, cfg)
    hold = _hold(report, "f1")
    assert hold["category"] == CATEGORY_RETENTION
    assert hold["reusable"] is None
    assert hold["candidate_comparisons"][0]["identity_verified"] is True
    assert hold["candidate_comparisons"][0]["confidence"] == "HIGH"
    assert hold["candidate_comparisons"][0]["persistence_allowed"] is False
    assert report["terms_holds"] == 1
    assert _plan_ids(plan_key_only_recovery(db, cfg)) == []


def test_manual_lock_is_authoritative_and_never_overwritten(tmp_path):
    cfg = _cfg(tmp_path, apply=True)
    db = _db(cfg)
    _track(db, "f1")
    db.set_manual_field_lock("f1", "key", "5B", source="manual")
    _researched(db, "f1", [_candidate(key="9A")])
    _analysis(db, "f1", key="9A", key_confidence="HIGH")

    report = classify_key_holds(db, cfg)
    hold = _hold(report, "f1")
    assert hold["category"] == CATEGORY_MANUAL
    assert hold["reusable"] is None
    assert _plan_ids(plan_key_only_recovery(db, cfg)) == []
    assert _decision(db, "f1") == {}


def test_identity_mismatch_low_confidence_and_disagreement_are_distinct(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)

    _track(db, "identity")
    _researched(db, "identity", [_candidate(key="9A", verification="Text only")])

    _track(db, "low_acoustic")
    _analysis(db, "low_acoustic", key="8A", key_confidence="LOW")

    _track(db, "disputed")
    _analysis(db, "disputed", key="8A", key_confidence="HIGH")
    _researched(db, "disputed", [_candidate(key="9A", confidence="HIGH")])

    report = classify_key_holds(db, cfg)
    assert _hold(report, "identity")["category"] == CATEGORY_IDENTITY
    assert _hold(report, "low_acoustic")["category"] == CATEGORY_LOW_ACOUSTIC
    disputed = _hold(report, "disputed")
    assert disputed["category"] == CATEGORY_DISAGREEMENT
    assert disputed["reusable"] is None
    assert disputed["conflicts"]
    assert report["counts"][CATEGORY_IDENTITY] == 1
    assert report["counts"][CATEGORY_LOW_ACOUSTIC] == 1
    assert report["counts"][CATEGORY_DISAGREEMENT] == 1
    assert _plan_ids(plan_key_only_recovery(db, cfg)) == []


def test_missing_and_resolved_are_reported_without_double_counting(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "missing")
    _analysis(db, "missing", bpm=150, key="", key_confidence="LOW")
    _track(db, "resolved")
    _analysis(db, "resolved", key="8A", key_confidence="HIGH")

    report = classify_key_holds(db, cfg)
    assert _hold(report, "missing")["category"] == CATEGORY_MISSING
    assert _hold(report, "resolved")["category"] == CATEGORY_RESOLVED
    assert report["total_tracks"] == 2
    assert sum(report["counts"].values()) == report["total_tracks"]
    assert report["counts"][CATEGORY_RESOLVED] == 1


# ---------------------------------------------------------------------------------------------
# Plan and apply
# ---------------------------------------------------------------------------------------------


def _recoverable_setup(tmp_path, *, apply: bool = True):
    cfg = _cfg(tmp_path, apply=apply)
    db = _db(cfg)
    _track(db, "f1")
    # Historical acoustic key (stale analyzer) plus a recording-verified catalogue value.
    _analysis(db, "f1", bpm=150, bpm_confidence="HIGH", key="8A", key_confidence="HIGH",
              analyzer_version="2.0.7")
    _researched(db, "f1", [_candidate(key="9A", confidence="HIGH")])
    # A BPM decision already accepted from that acoustic measurement must survive untouched.
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES ('f1', 'bpm', '150', 'HIGH', 'HIGH_LOCKED', 'acoustic', '2026-12-01T00:00:00Z')"
        )
    return cfg, db


def test_plan_recovers_a_recording_verified_key_from_cached_evidence(tmp_path):
    cfg, db = _recoverable_setup(tmp_path)
    report = classify_key_holds(db, cfg)
    hold = _hold(report, "f1")
    assert hold["category"] == CATEGORY_STALE_ACOUSTIC
    assert hold["reusable"]["key"] == "9A"
    assert hold["reusable"]["source"] == "recording_verified_catalogue"
    assert hold["next_action"] == "apply_cached_evidence"

    plan = plan_key_only_recovery(db, cfg)
    assert plan["mode"] == KEY_ONLY_PLAN_MODE
    assert plan["read_only"] is True
    assert plan["summary"]["new_provider_calls"] == 0
    assert plan["summary"]["new_audio_analyses"] == 0
    assert plan["summary"]["bpm_values_touched"] == 0
    assert _plan_ids(plan) == ["f1"]
    item = plan["items"][0]
    assert item["key"] == "9A"
    assert item["musical_key"] == "E minor"
    assert item["confidence"] == "HIGH"
    assert item["acoustic_bpm_preserved"] == 150
    assert plan["plan_sha256"] == plan_key_only_recovery(db, cfg)["plan_sha256"]


def test_apply_requires_the_exact_digest(tmp_path):
    cfg, db = _recoverable_setup(tmp_path)
    plan = plan_key_only_recovery(db, cfg)
    with pytest.raises(RuntimeError, match="confirm-sha256"):
        apply_key_only_recovery(
            db,
            cfg,
            plan,
            "0" * 64,
            journal_path=tmp_path / "key.jsonl",
        )
    assert _decision(db, "f1") == {}


def test_apply_is_refused_while_dry_run_is_on(tmp_path):
    cfg, db = _recoverable_setup(tmp_path, apply=False)
    plan = plan_key_only_recovery(db, cfg)
    result = apply_key_only_recovery(
        db, cfg, plan, plan["plan_sha256"], journal_path=tmp_path / "key.jsonl"
    )
    assert result["status"] == "refused"
    assert result["applied"] == 0
    assert _decision(db, "f1") == {}
    assert not (tmp_path / "key.jsonl").exists()


def test_apply_writes_the_key_only_and_preserves_bpm(tmp_path):
    cfg, db = _recoverable_setup(tmp_path)
    plan = plan_key_only_recovery(db, cfg)
    journal = tmp_path / "key_only.jsonl"
    result = apply_key_only_recovery(
        db, cfg, plan, plan["plan_sha256"], journal_path=journal
    )

    assert result["status"] == "applied"
    assert result["applied"] == 1
    assert result["bpm_values_preserved"] == 1
    assert result["bpm_values_written"] == 0

    key_decision = _decision(db, "f1", "key")
    assert key_decision["value"] == "9A"
    assert key_decision["level"] == "HIGH"
    assert key_decision["state"] == "HIGH_LOCKED"
    assert "key_only_recovery" in key_decision["reason"]

    bpm_decision = _decision(db, "f1", "bpm")
    assert bpm_decision["value"] == "150"
    assert bpm_decision["level"] == "HIGH"
    acoustic = db.get_acoustic_analysis("f1")
    assert acoustic["bpm"] == 150
    assert acoustic["bpm_confidence"] == "HIGH"
    assert acoustic["key"] == "8A"  # historical measurement retained, not deleted

    events = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines() if line]
    assert [event["event"] for event in events] == ["apply_key_only_recovery", "summary"]
    assert events[-1]["plan_sha256"] == plan["plan_sha256"]
    assert events[-1]["bpm_values_preserved"] == 1

    run = db.get_key_research_run()
    assert run["mode"] == "key_only_recovery_apply"
    assert run["status"] == "applied"


def test_apply_is_idempotent_and_journals_nothing_twice(tmp_path):
    cfg, db = _recoverable_setup(tmp_path)
    plan = plan_key_only_recovery(db, cfg)
    journal = tmp_path / "key_only.jsonl"
    first = apply_key_only_recovery(db, cfg, plan, plan["plan_sha256"], journal_path=journal)
    second = apply_key_only_recovery(db, cfg, plan, plan["plan_sha256"], journal_path=journal)

    assert first["applied"] == 1
    assert second["applied"] == 0
    assert second["status"] == "noop"
    assert second["skipped_items"][0]["reason"] == "already_applied"
    assert db.get_candidates("f1")  # evidence retained
    applied_events = [
        line for line in journal.read_text(encoding="utf-8").splitlines()
        if line and json.loads(line)["event"] == "apply_key_only_recovery"
    ]
    assert len(applied_events) == 1


def test_apply_holds_when_evidence_changed_after_approval(tmp_path):
    cfg, db = _recoverable_setup(tmp_path)
    plan = plan_key_only_recovery(db, cfg)
    # The catalogue value changes between approval and execution.
    _researched(db, "f1", [_candidate(key="10A", confidence="HIGH")])

    result = apply_key_only_recovery(
        db, cfg, plan, plan["plan_sha256"], journal_path=tmp_path / "key_only.jsonl"
    )
    assert result["applied"] == 0
    assert result["status"] == "failed"
    assert result["held_items"][0]["reason"] == "evidence_changed_since_approval"
    assert _decision(db, "f1") == {}


def test_apply_never_invents_a_key_for_missing_evidence(tmp_path):
    cfg = _cfg(tmp_path, apply=True)
    db = _db(cfg)
    _track(db, "f1")
    _analysis(db, "f1", bpm=150, key="", key_confidence="LOW")
    plan = plan_key_only_recovery(db, cfg)
    assert plan["items"] == []
    result = apply_key_only_recovery(
        db, cfg, plan, plan["plan_sha256"], journal_path=tmp_path / "key_only.jsonl"
    )
    assert result["applied"] == 0
    assert _decision(db, "f1") == {}


def test_stale_acoustic_key_counts_do_not_hide_terms_or_manual_holds(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    for fid in ("stale", "terms", "manual"):
        _track(db, fid)
    _analysis(db, "stale", key="8A", key_confidence="HIGH", analyzer_version="2.0.7")
    _researched(
        db,
        "terms",
        [_candidate(key="9A", family="sonovault", provider="SonoVault")],
    )
    db.set_manual_field_lock("manual", "key", "4B")

    report = classify_key_holds(db, cfg)
    assert report["stale_acoustic_holds"] == 1
    assert report["terms_holds"] == 1
    assert report["manual_protected"] == 1
    assert report["identity_holds"] == 0
    assert report["licensing_holds_are_confidence_holds"] is False
    assert report["audit_sha256"] == classify_key_holds(db, cfg)["audit_sha256"]
