"""v2.2.3.1 key audit -> plan reconciliation (option 35 vs option 36).

Production reported ``75`` recoverable keys in the key-hold audit (option 35) but only ``1``
proposed recovery in the key-only plan (option 36). The plan silently dropped every candidate whose
*transient resolver status* said "verified" with the same key, which is not proof that the key is
stored: the resolver recomputes its status from candidates and acoustic rows on every run.

These tests pin the corrected contract:

* the five reporting buckets are disjoint and reconcile by exact file ID;
* "already verified / no change required" means the key exists in the durable authority
  (``field_decisions`` / ``manual_field_locks``), never merely in a resolver result;
* a key that the resolver reports but the durable authority does not hold is proposed, not dropped;
* the existing safeguards (manual/user locks, stronger durable authority) still exclude candidates,
  and they do so with an explicit reason;
* a validated BPM is never touched.

Every fixture is local: no Google client, no provider call, no network and no audio analysis.
"""
from __future__ import annotations

from pathlib import Path

from musicvault.config import Config
from musicvault.core.acoustic import ACOUSTIC_ANALYZER_VERSION
from musicvault.core.key_recovery_audit import (
    BUCKET_ALREADY_VERIFIED,
    BUCKET_CACHED,
    BUCKET_CORRECTION,
    BUCKET_EXCLUDED,
    BUCKET_UPGRADE,
    apply_key_only_recovery,
    classify_key_holds,
    key_hold_report_lines,
    plan_key_only_recovery,
)
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata

SOURCE_ROOT = "root_source"
VAULT_ROOT = "root_vault"
STALE_ANALYZER = "2.0.7"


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


def _member(db: Database, fid: str) -> None:
    with db._get_connection() as conn, conn:
        conn.execute(
            """
            INSERT INTO root_membership(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous)
            VALUES ('source', ?, ?, 'folder_1', '["folder_1"]', 1, 0)
            ON CONFLICT(role, root_id, file_id) DO NOTHING
            """,
            (SOURCE_ROOT, fid),
        )


def _track(db: Database, fid: str, *, title: str = "Wolves") -> None:
    db.save_track(
        Track(
            fid,
            f"Da Tweekaz - {title}.flac",
            is_live_source=True,
            metadata=TrackMetadata(
                version="v1",
                artist="Da Tweekaz",
                title=title,
                duration=200.0,
                identity_origin="embedded",
                identity_confidence="verified_embedded",
            ),
        )
    )
    _member(db, fid)
    with db._get_connection() as conn, conn:
        conn.execute(
            "UPDATE tracks SET hydration_status='success', hydration_version='v1', "
            "hydration_method='embedded_ranged', hydration_attempts=1 WHERE file_id=?",
            (fid,),
        )


def _candidate(*, key: str = "9A", confidence: str = "HIGH", verification: str = "ISRC supported") -> Candidate:
    return Candidate(
        "GetSongBPM",
        "Wolves",
        ["Da Tweekaz"],
        duration=200.0,
        key=key,
        genre=["Hardstyle"],
        verification=verification,
        source_family="getsongbpm",
        content_version="v1",
        source_metadata={"key_confidence": confidence},
    )


def _researched(db: Database, fid: str, candidates) -> None:
    db.update_research_result(
        fid,
        "success",
        "v1",
        candidates=list(candidates),
        provider_calls={"_meta": {"lookup_complete": True}},
    )


def _analysis(
    db: Database,
    fid: str,
    *,
    bpm: int = 150,
    key: str = "",
    key_confidence: str = "HIGH",
    analyzer_version: str = ACOUSTIC_ANALYZER_VERSION,
) -> None:
    db.save_acoustic_analysis(
        {
            "file_id": fid,
            "content_version": "v1",
            "status": "completed",
            "bpm": bpm,
            "bpm_confidence": "HIGH",
            "key": key,
            "key_confidence": key_confidence,
            "analyzer_version": analyzer_version,
        }
    )


def _decision(
    db: Database,
    fid: str,
    field: str = "key",
    *,
    value: str = "",
    level: str = "MEDIUM",
    state: str = "MEDIUM_PROVISIONAL",
    reason: str = "test",
) -> None:
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES (?, ?, ?, ?, ?, ?, '2026-12-01T00:00:00Z') "
            "ON CONFLICT(file_id, field_name) DO UPDATE SET value=excluded.value, "
            "level=excluded.level, state=excluded.state, reason=excluded.reason",
            (fid, field, value, level, state, reason),
        )


def _read_decision(db: Database, fid: str, field: str = "key") -> dict:
    with db._get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM field_decisions WHERE file_id = ? AND field_name = ?", (fid, field)
        ).fetchone()
        return dict(row) if row else {}


def _hold(report: dict, fid: str) -> dict:
    for hold in report["holds"]:
        if hold["file_id"] == fid:
            return hold
    raise AssertionError(f"{fid} is missing from the report")


def _plan_ids(plan: dict) -> list:
    return [item["file_id"] for item in plan["items"]]


def _stale_agreeing_track(db: Database, fid: str, key: str = "8A") -> None:
    """The production shape: stale acoustic key plus a catalogue value that agrees with it.

    The resolver reports ``verified`` with that key, but nothing was ever stored in
    ``field_decisions`` — so there is no durable key yet.
    """
    _track(db, fid)
    _analysis(db, fid, key=key, key_confidence="HIGH", analyzer_version=STALE_ANALYZER)
    _researched(db, fid, [_candidate(key=key, confidence="HIGH")])


# ---------------------------------------------------------------------------------------------
# The production discrepancy: 75 recoverable vs 1 proposed
# ---------------------------------------------------------------------------------------------


def test_resolver_verified_key_without_durable_row_is_proposed_not_dropped(tmp_path):
    cfg = _cfg(tmp_path, apply=True)
    db = _db(cfg)
    _stale_agreeing_track(db, "f1")

    report = classify_key_holds(db, cfg)
    hold = _hold(report, "f1")
    # The transient resolver calls it verified — that alone must not mean "already applied".
    assert hold["status"] == "verified"
    assert hold["current_key"] == "8A"
    assert hold["durable_authority"]["present"] is False
    assert hold["recovery_bucket"] == BUCKET_CORRECTION
    assert hold["recovery_bucket_reason"] == "key_not_in_durable_authority"
    assert report["recovery_buckets"][BUCKET_CACHED] == 1
    assert report["recovery_buckets"][BUCKET_CORRECTION] == 1
    assert report["recovery_buckets"][BUCKET_ALREADY_VERIFIED] == 0
    assert report["recovery_reconciliation"]["reconciled"] is True
    assert report["durable_authority"]["resolver_verified_not_stored"] == 1

    plan = plan_key_only_recovery(db, cfg)
    assert _plan_ids(plan) == ["f1"]
    assert plan["items"][0]["recovery_kind"] == "persist_verified_key"
    assert plan["items"][0]["durable_authority_present"] is False
    assert plan["reconciliation"]["reconciled"] is True

    # Once the key really is stored, the next plan reports it as no change required.
    applied = apply_key_only_recovery(
        db, cfg, plan, plan["plan_sha256"], journal_path=tmp_path / "key.jsonl"
    )
    assert applied["status"] == "applied"
    assert _read_decision(db, "f1")["value"] == "8A"

    after = classify_key_holds(db, cfg)
    assert _hold(after, "f1")["recovery_bucket"] == BUCKET_ALREADY_VERIFIED
    assert _hold(after, "f1")["durable_authority"]["source"] == "field_decision"
    replan = plan_key_only_recovery(db, cfg)
    assert replan["items"] == []
    assert replan["summary"]["already_verified_no_change_required"] == 1
    assert replan["summary"]["recoverable_keys"] == 0
    # Both options now agree on the same number for the same library.
    assert replan["summary"]["cached_evidence_available"] == len(_plan_ids(replan)) + 1


def test_durable_authority_is_the_only_source_of_already_verified(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _stale_agreeing_track(db, "resolver_only")
    _stale_agreeing_track(db, "stored")
    _decision(db, "stored", value="8A", level="HIGH", state="HIGH_LOCKED")

    report = classify_key_holds(db, cfg)
    assert _hold(report, "resolver_only")["recovery_bucket"] == BUCKET_CORRECTION
    stored = _hold(report, "stored")
    assert stored["recovery_bucket"] == BUCKET_ALREADY_VERIFIED
    assert stored["durable_authority"]["present"] is True
    assert stored["recovery_bucket_reason"] == "durable_authority_already_matches"
    assert report["recovery_buckets"][BUCKET_CACHED] == 2
    assert report["recovery_buckets"][BUCKET_ALREADY_VERIFIED] == 1
    assert report["recovery_buckets"][BUCKET_CORRECTION] == 1
    assert report["durable_authority"]["resolver_verified_not_stored_file_ids"] == ["resolver_only"]
    assert plan_key_only_recovery(db, cfg)["reconciliation"]["plan_item_file_ids"] == [
        "resolver_only"
    ]


def test_manual_key_lock_is_in_the_durable_authority(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _stale_agreeing_track(db, "f1")
    db.set_manual_field_lock("f1", "key", "8A", source="manual")

    hold = _hold(classify_key_holds(db, cfg), "f1")
    assert hold["durable_authority"]["source"] == "manual_lock"
    assert hold["durable_authority"]["manual_locked"] is True
    assert hold["durable_authority"]["key"] == "8A"


# ---------------------------------------------------------------------------------------------
# Five-bucket reconciliation by exact file ID
# ---------------------------------------------------------------------------------------------


def _mixed_library(tmp_path: Path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)

    _stale_agreeing_track(db, "correction_missing")  # no durable key -> persist
    _stale_agreeing_track(db, "correction_changed")  # different stored key -> correct
    _decision(db, "correction_changed", value="5B", level="MEDIUM", state="MEDIUM_PROVISIONAL")

    _stale_agreeing_track(db, "upgrade")  # stored, but weaker authority
    _decision(db, "upgrade", value="8A", level="MEDIUM", state="MEDIUM_PROVISIONAL")

    _stale_agreeing_track(db, "already_stored")  # stored at equal authority -> no change
    _decision(db, "already_stored", value="8A", level="HIGH", state="HIGH_LOCKED")

    _stale_agreeing_track(db, "user_locked")  # explicit human decision -> excluded
    _decision(db, "user_locked", value="10B", level="USER", state="USER_LOCKED")

    _track(db, "reanalysis_only")  # no reusable evidence at all
    _analysis(db, "reanalysis_only", key="7A", key_confidence="HIGH", analyzer_version=STALE_ANALYZER)
    return cfg, db


def test_audit_and_plan_reconcile_by_exact_file_id(tmp_path):
    cfg, db = _mixed_library(tmp_path)
    report = classify_key_holds(db, cfg)
    plan = plan_key_only_recovery(db, cfg)

    buckets = report["recovery_buckets"]
    assert buckets[BUCKET_CACHED] == 5
    assert buckets[BUCKET_EXCLUDED] == 1
    assert buckets[BUCKET_ALREADY_VERIFIED] == 1
    assert buckets[BUCKET_UPGRADE] == 1
    assert buckets[BUCKET_CORRECTION] == 2
    assert sum(
        buckets[name]
        for name in (BUCKET_ALREADY_VERIFIED, BUCKET_UPGRADE, BUCKET_CORRECTION, BUCKET_EXCLUDED)
    ) == buckets[BUCKET_CACHED]
    assert report["recovery_reconciliation"]["reconciled"] is True

    by_id = report["recovery_bucket_file_ids"]
    assert set(by_id[BUCKET_CORRECTION]) == {"correction_missing", "correction_changed"}
    assert set(by_id[BUCKET_UPGRADE]) == {"upgrade"}
    assert set(by_id[BUCKET_ALREADY_VERIFIED]) == {"already_stored"}
    assert set(by_id[BUCKET_EXCLUDED]) == {"user_locked"}
    assert not (set(by_id[BUCKET_CORRECTION]) & set(by_id[BUCKET_UPGRADE]))
    assert not (set(by_id[BUCKET_CACHED]) & {"reanalysis_only"})

    assert report["excluded_candidate_reasons"] == {"existing_user_locked_decision": 1}
    assert [entry["file_id"] for entry in report["excluded_candidates"]] == ["user_locked"]
    assert report["excluded_candidates"][0]["durable_key"] == "10B"

    # Option 36 proposes exactly the corrections and upgrades; nothing else is written.
    reconciliation = plan["reconciliation"]
    assert reconciliation["reconciled"] is True
    assert reconciliation["cached_evidence_available"] == 5
    assert reconciliation["plan_items"] == 3
    assert set(reconciliation["plan_item_file_ids"]) == {
        "correction_missing",
        "correction_changed",
        "upgrade",
    }
    assert reconciliation["already_verified_file_ids"] == ["already_stored"]
    assert reconciliation["excluded_candidate_file_ids"] == ["user_locked"]
    assert reconciliation["partitioned"] == 5
    assert reconciliation["requires_targeted_reanalysis"] == 1
    assert reconciliation["requires_targeted_reanalysis_matches_ids"] is True
    assert set(_plan_ids(plan)) == set(reconciliation["plan_item_file_ids"])
    assert plan["summary"]["cached_evidence_available"] == report["recoverable_without_new_analysis"]
    assert plan["summary"]["counts_by_recovery_kind"] == {
        "correct_key": 1,
        "persist_verified_key": 1,
        "upgrade_authority": 1,
    }
    # The audit digest binds the plan to the exact audit it was built from.
    assert plan["audit_sha256"] == report["audit_sha256"]


def test_excluded_reasons_are_named_and_never_silent(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _stale_agreeing_track(db, "user_locked")
    _decision(db, "user_locked", value="10B", level="USER", state="USER_LOCKED")
    # Stored HIGH authority disagrees with MEDIUM evidence: preserve it, never downgrade it.
    _track(db, "stronger")
    _analysis(db, "stronger", key="8A", key_confidence="HIGH", analyzer_version=STALE_ANALYZER)
    _researched(db, "stronger", [_candidate(key="9A", confidence="MEDIUM")])
    _decision(db, "stronger", value="5B", level="HIGH", state="HIGH_LOCKED")
    # Equal authority, different key: a genuine correction the operator can approve.
    _stale_agreeing_track(db, "equal_authority")
    _decision(db, "equal_authority", value="5B", level="HIGH", state="HIGH_LOCKED")

    report = classify_key_holds(db, cfg)
    assert _hold(report, "user_locked")["recovery_bucket_reason"] == "existing_user_locked_decision"
    assert _hold(report, "stronger")["recovery_bucket_reason"] == "existing_stronger_durable_authority"
    assert _hold(report, "stronger")["next_action"] == "none"
    assert report["excluded_candidate_reasons"] == {
        "existing_stronger_durable_authority": 1,
        "existing_user_locked_decision": 1,
    }
    assert report["recovery_reconciliation"]["reconciled"] is True
    plan_ids = _plan_ids(plan_key_only_recovery(db, cfg))
    # Only the genuine correction is planned; both protected tracks stay out of the plan.
    assert plan_ids == ["equal_authority"]
    assert not set(plan_ids) & set(report["recovery_bucket_file_ids"][BUCKET_EXCLUDED])


# ---------------------------------------------------------------------------------------------
# Upgrade semantics
# ---------------------------------------------------------------------------------------------


def test_authority_upgrade_raises_the_level_and_is_idempotent(tmp_path):
    cfg = _cfg(tmp_path, apply=True)
    db = _db(cfg)
    _stale_agreeing_track(db, "f1")
    _decision(db, "f1", value="8A", level="MEDIUM", state="MEDIUM_PROVISIONAL", reason="previous run")

    plan = plan_key_only_recovery(db, cfg)
    assert _plan_ids(plan) == ["f1"]
    item = plan["items"][0]
    assert item["recovery_bucket"] == BUCKET_UPGRADE
    assert item["recovery_kind"] == "upgrade_authority"
    assert item["durable_previous_state"] == "MEDIUM_PROVISIONAL"
    assert item["durable_previous_level"] == "MEDIUM"
    assert item["key"] == "8A"
    assert item["previous_key"] == "8A"  # unchanged key, stronger authority

    first = apply_key_only_recovery(
        db, cfg, plan, plan["plan_sha256"], journal_path=tmp_path / "key.jsonl"
    )
    assert first["applied"] == 1
    stored = _read_decision(db, "f1")
    assert (stored["value"], stored["state"], stored["level"]) == ("8A", "HIGH_LOCKED", "HIGH")

    second = apply_key_only_recovery(
        db, cfg, plan, plan["plan_sha256"], journal_path=tmp_path / "key.jsonl"
    )
    assert second["applied"] == 0
    assert second["status"] == "noop"
    assert second["skipped_items"][0]["reason"] == "already_applied"


def test_apply_never_downgrades_a_stored_authority_level(tmp_path):
    cfg = _cfg(tmp_path, apply=True)
    db = _db(cfg)
    _stale_agreeing_track(db, "f1")
    plan = plan_key_only_recovery(db, cfg)
    # Between approval and apply, a stronger decision is stored for the same key.
    _decision(db, "f1", value="8A", level="HIGH", state="HIGH_LOCKED")

    result = apply_key_only_recovery(
        db, cfg, plan, plan["plan_sha256"], journal_path=tmp_path / "key.jsonl"
    )
    assert result["applied"] == 0
    assert result["skipped_items"][0]["reason"] == "already_applied"
    assert _read_decision(db, "f1")["state"] == "HIGH_LOCKED"


# ---------------------------------------------------------------------------------------------
# Safeguards and preserved evidence
# ---------------------------------------------------------------------------------------------


def test_key_correction_never_touches_a_validated_bpm(tmp_path):
    cfg = _cfg(tmp_path, apply=True)
    db = _db(cfg)
    _track(db, "f1")
    _analysis(db, "f1", bpm=150, key="8A", key_confidence="HIGH", analyzer_version=STALE_ANALYZER)
    _researched(db, "f1", [_candidate(key="9A", confidence="HIGH")])
    _decision(db, "f1", field="bpm", value="150", level="HIGH", state="HIGH_LOCKED", reason="acoustic")

    plan = plan_key_only_recovery(db, cfg)
    assert _plan_ids(plan) == ["f1"]
    assert plan["items"][0]["acoustic_bpm_preserved"] == 150
    assert plan["summary"]["bpm_values_touched"] == 0

    result = apply_key_only_recovery(
        db, cfg, plan, plan["plan_sha256"], journal_path=tmp_path / "key.jsonl"
    )
    assert result["applied"] == 1
    assert result["bpm_values_written"] == 0
    assert result["bpm_values_preserved"] == 1
    bpm = _read_decision(db, "f1", "bpm")
    assert (bpm["value"], bpm["level"], bpm["state"]) == ("150", "HIGH", "HIGH_LOCKED")
    acoustic = db.get_acoustic_analysis("f1")
    assert acoustic["bpm"] == 150
    assert acoustic["key"] == "8A"  # historical measurement retained


def test_disagreement_and_missing_evidence_stay_out_of_every_bucket(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "disputed")
    _analysis(db, "disputed", key="8A", key_confidence="HIGH")
    _researched(db, "disputed", [_candidate(key="9A", confidence="HIGH")])
    _track(db, "nothing")

    report = classify_key_holds(db, cfg)
    for fid in ("disputed", "nothing"):
        assert _hold(report, fid)["recovery_bucket"] is None
    assert report["recovery_buckets"] == {
        BUCKET_CACHED: 0,
        BUCKET_ALREADY_VERIFIED: 0,
        BUCKET_UPGRADE: 0,
        BUCKET_CORRECTION: 0,
        BUCKET_EXCLUDED: 0,
    }
    assert report["recovery_reconciliation"]["reconciled"] is True
    assert plan_key_only_recovery(db, cfg)["items"] == []


# ---------------------------------------------------------------------------------------------
# CLI parity (options 35 and 36)
# ---------------------------------------------------------------------------------------------


def test_cli_options_report_the_same_reconciled_counts(tmp_path, capsys):
    from musicvault.cli.v223 import run_key_hold_audit, run_key_only_recovery

    cfg, db = _mixed_library(tmp_path)

    audit = run_key_hold_audit(cfg, db, scope="all")
    audit_out = capsys.readouterr().out
    assert "Cached evidence available: 5" in audit_out
    assert "already verified, no change required: 1" in audit_out
    assert "confidence/authority upgrade available: 1" in audit_out
    assert "actual key correction available: 2" in audit_out
    assert "excluded candidates: 1" in audit_out

    plan = run_key_only_recovery(cfg, db, scope="all")
    plan_out = capsys.readouterr().out
    assert "Recoverable keys:" in plan_out
    assert "Cached evidence available:  5" in plan_out
    assert "Reconciled by file ID:" in plan_out
    assert plan["summary"]["recoverable_keys"] == 3

    assert plan["summary"]["cached_evidence_available"] == audit["recoverable_without_new_analysis"]
    assert plan["reconciliation"]["cached_evidence_available"] == audit["recoverable_without_new_analysis"]
    assert plan["reconciliation"]["already_verified_no_change_required"] == audit["recovery_buckets"][BUCKET_ALREADY_VERIFIED]
    assert plan["reconciliation"]["excluded_candidates"] == audit["recovery_buckets"][BUCKET_EXCLUDED]


def test_report_lines_name_every_bucket(tmp_path):
    cfg, db = _mixed_library(tmp_path)
    lines = key_hold_report_lines(classify_key_holds(db, cfg))
    text = "\n".join(lines)
    for fragment in (
        "Cached evidence available: 5",
        "already verified, no change required: 1",
        "confidence/authority upgrade available: 1",
        "actual key correction available: 2",
        "excluded candidates: 1",
        "excluded (existing_user_locked_decision): 1",
        "keys stored in the durable authority: 4",
    ):
        assert fragment in text, fragment
