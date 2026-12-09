"""v2.2.4 key provenance regressions.

Production finding: 75 durable key decisions were attributed to "Local Acoustic DSP" while being read
as recording-verified catalogue evidence. The tests pin the real cause (the first-party acoustic
candidate carries an ``ISRC supported``/``Duration supported`` label that describes the file, not an
independent catalogue match) and the remediation contract.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from musicvault.core.key_provenance import (
    CLASS_PROVENANCE_CORRECTION,
    CLASS_REANALYSIS,
    CLASS_UNRESOLVED,
    CLASS_VALID,
    apply_key_provenance_remediation,
    audit_key_decisions,
    build_key_provenance_remediation_plan,
)
from musicvault.core.key_recovery import apply_key_recovery, evaluate_key_state
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata


def _db(tmp_path) -> Database:
    return Database(tmp_path / "lib.db")


def _track(db: Database, fid: str = "f1", *, version: str = "v1") -> None:
    db.save_track(
        Track(
            file_id=fid,
            name=f"Artist - {fid}.flac",
            is_live_source=True,
            metadata=TrackMetadata(
                version=version,
                artist="Artist",
                title=fid,
                duration=200.0,
                identity_origin="embedded",
            ),
        )
    )
    with db._get_connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO root_membership "
            "(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
            "VALUES ('source', 'src', ?, '', '[]', 1, 0)",
            (fid,),
        )


def _candidate(
    *,
    key: str = "8A",
    provider: str = "Local Acoustic DSP",
    family: str = "local_acoustic",
    verification: str = "ISRC supported",
    confidence: str = "HIGH",
    version: str = "v1",
    analyzer_version: str = "2.2.0",
    metadata: dict | None = None,
) -> Candidate:
    return Candidate(
        provider=provider,
        title="Artist - f1",
        artists=["Artist"],
        duration=200.0,
        key=key,
        source_family=family,
        verification=verification,
        content_version=version,
        match_confidence="exact",
        source_metadata={
            "key_confidence": confidence,
            "analyzer_version": analyzer_version,
            **(metadata or {}),
        },
    )


def _acoustic(
    db: Database,
    fid: str = "f1",
    *,
    key: str = "8A",
    confidence: str = "HIGH",
    analyzer_version: str = "2.2.0",
    bpm: int | None = 150,
) -> None:
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO acoustic_analyses "
            "(file_id, content_version, status, key, key_confidence, analyzer_version, "
            "bpm, raw_bpm, bpm_confidence) "
            "VALUES (?, 'v1', 'completed', ?, ?, ?, ?, ?, ?)",
            (fid, key, confidence, analyzer_version, bpm, float(bpm) if bpm else None, "HIGH"),
        )


def _decision(
    db: Database,
    fid: str = "f1",
    *,
    key: str = "8A",
    reason: str = "",
    level: str = "HIGH",
    state: str = "HIGH_LOCKED",
) -> None:
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO field_decisions "
            "(file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES (?, 'key', ?, ?, ?, ?, '2026-12-09T00:00:00Z')",
            (fid, key, level, state, reason),
        )


def _decision_row(db: Database, fid: str = "f1") -> dict:
    with db._get_connection() as conn:
        row = conn.execute(
            "SELECT value, level, state, reason FROM field_decisions "
            "WHERE file_id = ? AND field_name = 'key'",
            (fid,),
        ).fetchone()
    return dict(row)


# ------------------------------------------------------------------------------------------------
# Attribution
# ------------------------------------------------------------------------------------------------


def test_first_party_acoustic_candidate_is_never_recording_verified():
    state = evaluate_key_state(
        {"file_id": "f1", "version": "v1"},
        [_candidate(key="8A", verification="ISRC supported", confidence="HIGH")],
    )
    assert state.status == "verified"
    assert state.current_key == "8A"
    assert state.provenance.startswith("acoustic:")
    assert "local_acoustic" in state.provenance
    assert state.provenance_detail["evidence_class"] == "acoustic"
    assert state.provenance_detail["recording_verified"] is False
    assert "identity_verified" not in state.acceptance_reason
    assert state.acceptance_reason == "first_party_acoustic_HIGH_exact_file"


def test_catalogue_key_names_its_family_and_verification():
    state = evaluate_key_state(
        {"file_id": "f1", "version": "v1"},
        [
            _candidate(
                key="8A",
                provider="MusicBrainz",
                family="musicbrainz",
                verification="ISRC supported",
                confidence="MEDIUM",
            )
        ],
    )
    assert state.status == "verified"
    assert state.provenance == "catalogue:musicbrainz:ISRC supported:MEDIUM"
    assert state.provenance_detail["recording_verified"] is True
    assert state.provenance_detail["first_party"] is False
    assert "provider_ISRC supported_MEDIUM" in state.acceptance_reason


def test_stale_acoustic_key_is_retained_but_never_labelled_catalogue():
    state = evaluate_key_state(
        {
            "file_id": "f1",
            "acoustic_key": "8A",
            "acoustic_confidence": "HIGH",
            "acoustic_status": "completed",
            "analyzer_version": "2.0.7",
        },
        [],
    )
    # Historical acceptance is preserved (v2.2.0 precedent), but the label says acoustic + stale.
    assert state.status == "verified"
    assert state.provenance.startswith("acoustic:")
    assert state.provenance.endswith("stale_analyzer")
    assert "catalogue" not in state.provenance
    assert state.provenance_detail["recording_verified"] is False


def test_stale_first_party_candidate_is_never_accepted_as_current_evidence():
    state = evaluate_key_state(
        {"file_id": "f1", "version": "v1"},
        [_candidate(key="8A", verification="ISRC supported", analyzer_version="2.0.7")],
    )
    assert state.accepted is False
    assert state.status == "provisional"
    assert "catalogue" not in state.provenance
    assert state.candidate_keys[0]["identity_verified"] is False
    assert state.candidate_keys[0]["decision"] == "stale_first_party_evidence"


def test_mixed_agreement_is_reported_as_mixed_not_catalogue_only():
    state = evaluate_key_state(
        {
            "file_id": "f1",
            "version": "v1",
            "acoustic_key": "8A",
            "acoustic_confidence": "HIGH",
            "acoustic_status": "completed",
            "analyzer_version": "2.2.0",
        },
        [
            _candidate(
                key="8A",
                provider="MusicBrainz",
                family="musicbrainz",
                verification="ISRC supported",
                confidence="MEDIUM",
            )
        ],
    )
    assert state.provenance.startswith("acoustic+catalogue:")
    assert state.provenance_detail["evidence_class"] == "acoustic+catalogue"
    assert state.provenance_detail["recording_verified"] is True


# ------------------------------------------------------------------------------------------------
# Key-only apply preserves BPM
# ------------------------------------------------------------------------------------------------


def test_key_apply_preserves_bpm_and_records_real_evidence_class(tmp_path):
    db = _db(tmp_path)
    _track(db)
    _acoustic(db, key="8A", confidence="HIGH", analyzer_version="2.2.0", bpm=150)
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO field_decisions "
            "(file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES ('f1', 'bpm', '150', 'HIGH', 'HIGH_LOCKED', 'seeded', '2026-12-09T00:00:00Z')"
        )
    cfg = SimpleNamespace(dry_run=False, key_recovery_apply_enabled=True, provider_terms_cleared=False)
    journal = tmp_path / "key-journal.jsonl"
    plan = {"scope": "all", "preview_hash": "abc123", "work": [{"file_id": "f1"}]}

    result = apply_key_recovery(
        cfg, db, plan, approval_hash="abc123", journal_path=journal
    )

    assert result["applied"] == 1
    assert result["bpm_values_written"] == 0
    assert result["bpm_values_changed"] == []
    assert result["applied_items"][0]["evidence_class"] == "acoustic"
    assert result["applied_items"][0]["recording_verified"] is False
    with db._get_connection() as conn:
        bpm = conn.execute(
            "SELECT value FROM field_decisions WHERE file_id='f1' AND field_name='bpm'"
        ).fetchone()
        acoustic_bpm = conn.execute(
            "SELECT bpm FROM acoustic_analyses WHERE file_id='f1'"
        ).fetchone()
    assert bpm["value"] == "150"
    assert acoustic_bpm["bpm"] == 150
    # The stored reason names the class, the family and the verification.
    reason = _decision_row(db)["reason"]
    assert reason.startswith("key_recovery:acoustic:local_acoustic:own_file")
    assert "catalogue" not in reason


# ------------------------------------------------------------------------------------------------
# Read-only audit
# ------------------------------------------------------------------------------------------------


def test_audit_is_read_only_and_finds_the_misattribution(tmp_path):
    db = _db(tmp_path)
    _track(db)
    # The production shape: value supported by a catalogue, reason names the acoustic provider.
    db.save_candidates(
        "f1",
        [
            _candidate(
                key="8A",
                provider="MusicBrainz",
                family="musicbrainz",
                verification="ISRC supported",
                confidence="MEDIUM",
            )
        ],
        content_version="v1",
    )
    _decision(db, reason="key_only_recovery:provider:Local Acoustic DSP")

    audit = audit_key_decisions(db, None)

    assert audit["read_only"] is True
    assert audit["writes"] == 0
    assert audit["decisions_audited"] == 1
    assert audit["counts"][CLASS_PROVENANCE_CORRECTION] == 1
    item = audit["items"][0]
    assert item["file_id"] == "f1"
    assert item["supporting_catalogue_families"] == ["musicbrainz"]
    assert item["suggested_reason"].startswith("key_provenance:catalogue:musicbrainz:")
    assert item["value_unchanged"] is True
    # Nothing was written by the audit.
    assert _decision_row(db)["reason"] == "key_only_recovery:provider:Local Acoustic DSP"


def test_audit_accepts_a_correct_catalogue_attribution(tmp_path):
    db = _db(tmp_path)
    _track(db)
    db.save_candidates(
        "f1",
        [
            _candidate(
                key="8A",
                provider="MusicBrainz",
                family="musicbrainz",
                verification="ISRC supported",
                confidence="MEDIUM",
            )
        ],
        content_version="v1",
    )
    _decision(
        db,
        reason="key_recovery:catalogue:musicbrainz:ISRC supported:MEDIUM",
        level="MEDIUM",
        state="MEDIUM_PROVISIONAL",
    )

    audit = audit_key_decisions(db, None)

    assert audit["counts"][CLASS_VALID] == 1
    assert audit["items"][0]["classification"] == CLASS_VALID


def test_audit_marks_stale_acoustic_only_value_for_reanalysis(tmp_path):
    db = _db(tmp_path)
    _track(db)
    _acoustic(db, key="8A", confidence="HIGH", analyzer_version="2.0.7")
    _decision(db, reason="key_recovery:acoustic:local_acoustic:own_file:HIGH")

    audit = audit_key_decisions(db, None)

    assert audit["counts"][CLASS_REANALYSIS] == 1
    assert audit["items"][0]["acoustic_support"]["current_for_key"] is False


def test_audit_marks_unsupported_value_unresolved(tmp_path):
    db = _db(tmp_path)
    _track(db)
    _decision(db, reason="key_recovery:provider:unknown source")

    audit = audit_key_decisions(db, None)

    assert audit["counts"][CLASS_UNRESOLVED] == 1


def test_audit_never_awards_catalogue_credit_to_a_first_party_candidate(tmp_path):
    db = _db(tmp_path)
    _track(db)
    db.save_candidates(
        "f1",
        [_candidate(key="8A", verification="ISRC supported", confidence="HIGH")],
        content_version="v1",
    )
    _decision(db, reason="key_recovery:provider:Local Acoustic DSP")

    audit = audit_key_decisions(db, None)

    item = audit["items"][0]
    assert item["supporting_catalogue_families"] == []
    assert item["classification"] == CLASS_VALID  # acoustic value, acoustic label: honest
    assert item["evidence_class"] == "acoustic"


# ------------------------------------------------------------------------------------------------
# Remediation plan and apply
# ------------------------------------------------------------------------------------------------


def _misattributed_db(tmp_path) -> Database:
    db = _db(tmp_path)
    _track(db)
    db.save_candidates(
        "f1",
        [
            _candidate(
                key="8A",
                provider="MusicBrainz",
                family="musicbrainz",
                verification="ISRC supported",
                confidence="MEDIUM",
            )
        ],
        content_version="v1",
    )
    _decision(db, key="8A", reason="key_only_recovery:provider:Local Acoustic DSP")
    return db


def test_remediation_plan_is_digest_bound_and_value_free(tmp_path):
    db = _misattributed_db(tmp_path)
    audit = audit_key_decisions(db, None)
    plan = build_key_provenance_remediation_plan(db, audit)

    assert plan["summary"]["items"] == 1
    assert plan["summary"]["value_changes"] == 0
    assert plan["safety"]["changes"] == "reason text only"
    item = plan["items"][0]
    assert item["from_reason"] == "key_only_recovery:provider:Local Acoustic DSP"
    assert item["to_reason"].startswith("key_provenance:catalogue:musicbrainz:")
    assert item["value_change"] is False
    assert len(plan["plan_sha256"]) == 64


def test_remediation_refuses_a_wrong_digest(tmp_path):
    db = _misattributed_db(tmp_path)
    plan = build_key_provenance_remediation_plan(db, audit_key_decisions(db, None))

    with pytest.raises(RuntimeError, match="digest"):
        apply_key_provenance_remediation(
            db,
            plan,
            approval_sha256="0" * 64,
            journal_path=tmp_path / "j.jsonl",
            allow_local_apply=True,
        )
    assert _decision_row(db)["reason"] == "key_only_recovery:provider:Local Acoustic DSP"


def test_remediation_refuses_in_dry_run(tmp_path):
    db = _misattributed_db(tmp_path)
    plan = build_key_provenance_remediation_plan(db, audit_key_decisions(db, None))

    result = apply_key_provenance_remediation(
        db,
        plan,
        approval_sha256=plan["plan_sha256"],
        journal_path=tmp_path / "j.jsonl",
        config=SimpleNamespace(dry_run=True),
    )

    assert result["status"] == "refused"
    assert result["applied"] == 0
    assert "DRY_RUN" in result["reason"]
    assert _decision_row(db)["reason"] == "key_only_recovery:provider:Local Acoustic DSP"


def test_remediation_rewrites_reason_only_and_journals_the_original(tmp_path):
    db = _misattributed_db(tmp_path)
    plan = build_key_provenance_remediation_plan(db, audit_key_decisions(db, None))
    journal = tmp_path / "provenance.jsonl"

    result = apply_key_provenance_remediation(
        db,
        plan,
        approval_sha256=plan["plan_sha256"],
        journal_path=journal,
        allow_local_apply=True,
    )

    assert result["status"] == "applied"
    assert result["applied"] == 1
    assert result["keys_changed"] == 0
    assert result["bpm_values_written"] == 0
    assert result["deletes"] == 0
    row = _decision_row(db)
    assert row["value"] == "8A"
    assert row["level"] == "HIGH"
    assert row["state"] == "HIGH_LOCKED"
    assert row["reason"].startswith("key_provenance:catalogue:musicbrainz:")
    lines = [json.loads(line) for line in journal.read_text().splitlines() if line.strip()]
    assert lines[0]["from_reason"] == "key_only_recovery:provider:Local Acoustic DSP"
    assert lines[0]["value_changed"] is False
    assert lines[-1]["event"] == "summary"


def test_remediation_holds_on_reason_drift(tmp_path):
    db = _misattributed_db(tmp_path)
    plan = build_key_provenance_remediation_plan(db, audit_key_decisions(db, None))
    with db._get_connection() as conn, conn:
        conn.execute(
            "UPDATE field_decisions SET reason = 'changed_after_approval' "
            "WHERE file_id = 'f1' AND field_name = 'key'"
        )

    result = apply_key_provenance_remediation(
        db,
        plan,
        approval_sha256=plan["plan_sha256"],
        journal_path=tmp_path / "j.jsonl",
        allow_local_apply=True,
    )

    assert result["applied"] == 0
    assert result["held"] == 1
    assert result["held_items"][0]["reason"] == "reason_text_drifted_since_approval"
    assert _decision_row(db)["reason"] == "changed_after_approval"
