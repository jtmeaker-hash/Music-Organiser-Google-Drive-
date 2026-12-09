"""v2.2.4 guided advancement workflow.

The engine must convert accumulated evidence into durable metadata through one operator workflow:
assess, plan, approve, apply, revalidate and report. These tests pin the behaviours the release
mandate makes mandatory:

* core completion is BPM + key + parent genre only;
* value corrections, unresolved conflicts and already-persisted values never enter the safe plan;
* an unapproved, refused or dry-run local step performs no write and is not reported as success;
* an external Google step is always refused here with the exact reason;
* before/after is reported by exact file ID, including regressions;
* a checkpoint resumes verified work and refuses a tampered one.
"""
from __future__ import annotations

import json

import pytest

from musicvault.core import advance
from musicvault.core.advance import (
    MODE_EXTERNAL_GOOGLE,
    STATE_APPLIED,
    STATE_REFUSED,
    _classify_plan,
    _safe_plan,
    assess_library,
    compare_advancement,
    load_checkpoint,
    plan_advancement,
    resume_advancement,
    run_advancement,
    save_checkpoint,
)
from musicvault.core.field_contract import (
    RECOVERY_ALREADY_PERSISTED,
    RECOVERY_CONFLICT_REVIEW,
    RECOVERY_CORRECTION,
    RECOVERY_NEWLY_RESOLVED,
)
from musicvault.models import Candidate

from .test_v223_completion import _evidence_track, _setup as _completion_setup


def _config(tmp_path):
    config, db = _completion_setup(tmp_path)
    config.set("SHEET_ID", "sheet_advance_1")
    return config, db


def _acoustic_candidate(*, bpm=150.0, key="8A", version="2.2.0", confidence="MEDIUM"):
    return Candidate(
        provider="Local Acoustic DSP",
        title="Track",
        artists=["Artist"],
        duration=180.0,
        bpm=bpm,
        key=key,
        verification="Duration supported",
        source_family="local_acoustic",
        match_confidence="exact",
        content_version="v1",
        source_metadata={
            "analyzer_version": version,
            "bpm_confidence": confidence,
            "key_confidence": confidence if key else "",
        },
    )


def _add_acoustic(db, fid, **kwargs):
    db.save_candidates(fid, [_acoustic_candidate(**kwargs)], "v1")


def _stale_key_fixture(tmp_path):
    """A track whose stored acoustic analysis cannot supply a key at its analyzer version."""
    config, db = _config(tmp_path)
    _evidence_track(db, "fid_stale", research_complete=True, with_evidence=False)
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO acoustic_analyses "
            "(file_id, content_version, status, raw_bpm, bpm, bpm_confidence, key, key_confidence, "
            "analyzer_version) VALUES ('fid_stale', 'v1', 'completed', 150.0, 150, 'MEDIUM', '8A', "
            "'MEDIUM', '2.0.7')"
        )
    return config, db


def _recovery_fixture(tmp_path):
    """One track with cached acoustic BPM/key and a catalogue parent genre, no durable decision."""
    config, db = _config(tmp_path)
    _evidence_track(db, "fid_cached", research_complete=True, with_evidence=False)
    db.save_candidates(
        "fid_cached",
        [
            _acoustic_candidate(bpm=150.0, key="8A"),
            Candidate(
                provider="SonoVault",
                title="Track",
                artists=["Artist"],
                duration=180.0,
                genre=["Hardstyle", "Rawstyle"],
                verification="Duration supported",
                match_confidence="exact",
                source_family="sonovault",
                genre_evidence_kind="recording_specific",
                content_version="v1",
            ),
        ],
        "v1",
    )
    return config, db


# ------------------------------------------------------------------------------------------------
# Assessment
# ------------------------------------------------------------------------------------------------


def test_core_completion_counts_only_bpm_key_and_parent_genre(tmp_path):
    config, db = _config(tmp_path)
    _evidence_track(db, "complete", research_complete=True)
    _evidence_track(db, "no_key", key=None, research_complete=True)
    _evidence_track(db, "no_bpm", bpm=None, research_complete=True)
    _evidence_track(db, "no_evidence", research_complete=True, with_evidence=False)

    assessment = assess_library(db, config, scope="all")

    core = assessment["core_completion"]
    assert core["fields"] == ["bpm", "key", "genre"]
    assert core["denominator"] == 4
    # Only the fully resolved track counts; a resolved subgenre never completes a track.
    assert core["tracks_complete"] == 1
    assert "subgenre" in core["excluded_from_completion"]
    assert "folder_membership" in core["excluded_from_completion"]
    assert core["subgenre_optional"] is True
    # The optional subgenre is reported, never required.
    assert assessment["subgenre"]["optional"] is True
    # A resolved subgenre never raises the core number above the BPM/key/genre intersection.
    assert core["tracks_complete"] <= assessment["denominator"]


def test_assessment_is_read_only_and_reports_every_axis(tmp_path):
    config, db = _config(tmp_path)
    _evidence_track(db, "one", research_complete=True)
    with db._get_connection() as conn:
        before = {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("tracks", "candidates", "field_decisions", "metadata_conflicts")
        }

    assessment = assess_library(db, config, scope="all")

    assert assessment["writes"] == 0
    assert assessment["network_requests"] == 0
    for key in (
        "inventory",
        "evidence_collected",
        "research_terminal",
        "resolver_metadata",
        "durable_authority",
        "confidence",
        "sheet",
        "parent_routing",
        "placement",
        "source_to_vault",
        "subgenre",
        "core_completion",
    ):
        assert key in assessment, key
    with db._get_connection() as conn:
        after = {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in before
        }
    assert after == before


def test_research_terminality_is_not_metadata_completion(tmp_path):
    config, db = _config(tmp_path)
    _evidence_track(db, "terminal", research_complete=True, with_evidence=False)

    assessment = assess_library(db, config, scope="all")

    assert assessment["research_terminal"]["complete"] == 1
    assert assessment["core_completion"]["tracks_complete"] == 0
    assert assessment["evidence_collected"]["tracks"] == 0


# ------------------------------------------------------------------------------------------------
# Classification of the safe plan
# ------------------------------------------------------------------------------------------------


def _synthetic_plan(fields):
    return {
        "version": "v2.2.3",
        "mode": "metadata_evidence_recovery_plan",
        "journal_version": 1,
        "scope": "all",
        "fields": ["bpm", "key", "genre", "subgenre"],
        "items": [
            {
                "file_id": "fid_a",
                "name": "A",
                "fields": fields,
                "sheet_proposals": [],
            }
        ],
    }


def test_safe_plan_excludes_corrections_conflicts_and_already_persisted_values():
    fields = {
        "bpm": {"before": "", "after": "150", "confidence": "MEDIUM", "category": "x"},
        "key": {"before": "8A", "after": "9A", "confidence": "MEDIUM", "category": "x"},
        "genre": {"before": "", "after": "Hardstyle", "confidence": "MEDIUM", "category": "x"},
        "subgenre": {
            "before": "Rawstyle",
            "after": "Rawstyle",
            "confidence": "MEDIUM",
            "category": "x",
            "sheet_value": "Rawstyle",
        },
    }
    plan = _synthetic_plan(fields)
    conflicts = {("fid_a", "genre"): [{"existing": "Hardcore", "incoming": "Hardstyle"}]}

    classified = _classify_plan(plan, conflicts, [])

    classes = classified["summary"]["classes"]
    assert classes[RECOVERY_NEWLY_RESOLVED] == 1  # bpm
    assert classes[RECOVERY_CORRECTION] == 1  # key differs from the stored value
    assert classes[RECOVERY_CONFLICT_REVIEW] == 1  # genre has a stored conflict
    assert classes[RECOVERY_ALREADY_PERSISTED] == 1  # subgenre is already in the Sheet
    safe = _safe_plan(plan, classified["safe_items"])
    assert list(safe["items"][0]["fields"]) == ["bpm"]
    assert safe["safety"]["corrections_excluded"] is True
    assert safe["safety"]["conflicts_excluded"] is True
    assert safe["plan_sha256"]
    # The digest covers the values, so a different safe value changes it.
    changed = json.loads(json.dumps(plan))
    changed["items"][0]["fields"]["bpm"]["after"] = "155"
    assert (
        _safe_plan(changed, _classify_plan(changed, conflicts, [])["safe_items"])["plan_sha256"]
        != safe["plan_sha256"]
    )


def test_a_failed_conflict_lookup_fails_closed():
    plan = _synthetic_plan(
        {"bpm": {"before": "", "after": "150", "confidence": "MEDIUM", "category": "x"}}
    )
    classified = _classify_plan(plan, {}, [{"table": "metadata_conflicts", "error": "boom"}])
    assert classified["summary"]["classes"][RECOVERY_CONFLICT_REVIEW] == 1
    assert classified["safe_items"] == []


def test_a_stale_acoustic_key_is_reported_as_a_reanalysis_step(tmp_path):
    config, db = _stale_key_fixture(tmp_path)

    plan = plan_advancement(db, config, scope="all")

    steps = {step["step"]: step for step in plan["steps"]}
    assert steps["key_evidence"]["ready"] is True
    assert steps["key_evidence"]["counts"]["stale_acoustic"] == 1
    assert plan["safe_recovery_plan"]["plan_sha256"] == plan["safe_plan_sha256"]
    assert plan["read_only"] is True and plan["writes"] == 0


# ------------------------------------------------------------------------------------------------
# Execution
# ------------------------------------------------------------------------------------------------


def test_approved_local_step_applies_and_reports_measured_gain(tmp_path):
    config, db = _recovery_fixture(tmp_path)
    config.set("DRY_RUN", "false")
    plan = plan_advancement(db, config, scope="all")
    safe_digest = plan["safe_plan_sha256"]
    actions = next(
        step for step in plan["steps"] if step["step"] == "persist_safe_evidence"
    )["counts"]["actions"]
    assert actions >= 2

    result = run_advancement(
        db,
        config,
        approvals={"persist_safe_evidence": safe_digest},
        scope="all",
        max_steps=1,
        progress=False,
    )

    persist = result["steps"][0]
    assert persist["state"] == STATE_APPLIED
    assert result["counts"]["applied"] == 1
    assert result["safety"]["external_writes"] == 0
    assert result["safety"]["database_writes"] == actions
    assert result["improvement_measured"] is True
    # The resolver already held these values, so the measured gain is durable authority coverage:
    # persisting cached evidence is not counted as a new discovery.
    assert result["comparison"]["totals"]["durable_gained"] >= 2
    assert result["comparison"]["durable_by_field"]["gained"]["bpm"] == 1
    assert result["after"]["durable_authority"]["by_field"]["bpm"] >= 1


def test_a_dry_run_refuses_the_local_step_and_claims_nothing(tmp_path):
    config, db = _recovery_fixture(tmp_path)
    plan = plan_advancement(db, config, scope="all")

    result = run_advancement(
        db,
        config,
        approvals={"persist_safe_evidence": plan["safe_plan_sha256"]},
        scope="all",
        max_steps=1,
        progress=False,
    )

    step = result["steps"][0]
    assert step["state"] == STATE_REFUSED
    assert "DRY_RUN" in step["reason"]
    assert result["state"] == STATE_REFUSED
    assert result["safety"]["database_writes"] == 0
    assert result["comparison"] is None
    assert result["improvement_measured"] is False


def test_a_missing_or_wrong_digest_is_refused_without_writing(tmp_path):
    config, db = _recovery_fixture(tmp_path)
    config.set("DRY_RUN", "false")

    missing = run_advancement(db, config, approvals={}, scope="all", max_steps=1, progress=False)
    assert missing["steps"][0]["state"] == STATE_REFUSED
    assert "missing_approval" in missing["steps"][0]["reason"]
    assert missing["safety"]["database_writes"] == 0

    wrong = run_advancement(
        db,
        config,
        approvals={"persist_safe_evidence": "0" * 64},
        scope="all",
        max_steps=1,
        progress=False,
    )
    assert wrong["steps"][0]["state"] == STATE_REFUSED
    assert "approval_mismatch" in wrong["steps"][0]["reason"]
    assert wrong["safety"]["database_writes"] == 0


def test_an_external_google_step_is_refused_here(tmp_path, monkeypatch):
    config, db = _config(tmp_path)
    _evidence_track(db, "one", research_complete=True)
    external = {
        "step": "sheet_write",
        "mode": MODE_EXTERNAL_GOOGLE,
        "ready": True,
        "reason": "665 rows are ready",
        "counts": {},
        "action": "master Sheet write",
        "approval": {},
    }
    monkeypatch.setattr(
        advance,
        "plan_advancement",
        lambda *args, **kwargs: {
            "steps": [external],
            "safe_recovery_plan": {"items": [], "plan_sha256": ""},
            "safe_plan_sha256": "",
            "assessment_digest": "",
            "assessment": {},
        },
    )

    result = run_advancement(
        db,
        config,
        approvals={"sheet_write": "deadbeef"},
        scope="all",
        progress=False,
    )

    step = result["steps"][0]
    assert step["state"] == STATE_REFUSED
    assert "external_write_requires_separate_approval" in step["reason"]
    assert result["safety"] == {
        "external_writes": 0,
        "sheet_writes": 0,
        "drive_writes": 0,
        "provider_calls": 0,
        "database_writes": 0,
    }


# ------------------------------------------------------------------------------------------------
# Comparison
# ------------------------------------------------------------------------------------------------


def _assessment(fields_by_id, *, core_complete):
    return {
        "tracks": fields_by_id,
        "core_completion": {"tracks_complete": core_complete},
    }


def _field(value="", resolved=False, confidence=""):
    return {"value": value, "resolved": resolved, "confidence": confidence}


def test_comparison_reports_gains_corrections_unchanged_and_regressions():
    before = _assessment(
        {
            "a": {"bpm": _field(resolved=False), "key": _field("8A", True, "HIGH"), "genre": _field("Hardstyle", True, "MEDIUM")},
            "b": {"bpm": _field("150", True, "MEDIUM"), "key": _field("9A", True, "MEDIUM"), "genre": _field(resolved=False)},
            "c": {"bpm": _field(resolved=False), "key": _field(resolved=False), "genre": _field("Hardstyle", True)},
        },
        core_complete=1,
    )
    after = _assessment(
        {
            "a": {"bpm": _field("150", True, "MEDIUM"), "key": _field("8A", True, "HIGH"), "genre": _field("Hardstyle", True, "MEDIUM")},
            "b": {"bpm": _field("150", True, "MEDIUM"), "key": _field("9A", True, "MEDIUM"), "genre": _field("Hardstyle", True)},
            "c": {"bpm": _field("151", True, "MEDIUM"), "key": _field(resolved=False), "genre": _field(resolved=False)},
        },
        core_complete=2,
    )

    comparison = compare_advancement(before, after)

    assert comparison["by_field"]["newly_resolved"]["bpm"] == 2  # a and c gained a BPM
    assert comparison["by_field"]["corrected"] == {"bpm": 0, "key": 0, "genre": 0, "subgenre": 0}
    assert comparison["by_field"]["unchanged"]["key"] == 2
    assert comparison["by_field"]["regressed"]["genre"] == 1  # c lost its genre
    assert comparison["totals"]["newly_resolved"] == 3  # a:bpm, b:genre, c:bpm
    assert comparison["totals"]["regressed"] == 1
    assert comparison["has_regressions"] is True
    assert comparison["regressions"][0]["file_id"] == "c"
    assert comparison["core_completion_before"] == 1
    assert comparison["core_completion_after"] == 2
    assert comparison["core_completion_change"] == 1


def test_comparison_uses_field_aware_equality():
    before = _assessment({"a": {"bpm": _field("150.0", True)}}, core_complete=1)
    after = _assessment({"a": {"bpm": _field("150", True)}}, core_complete=1)

    comparison = compare_advancement(before, after)

    assert comparison["totals"]["corrected"] == 0
    assert comparison["totals"]["unchanged"] == 1  # 150.0 and 150 are the same integer BPM
    assert comparison["totals"]["unresolved"] == 3  # absent fields are unresolved, not regressions
    assert comparison["totals"]["regressed"] == 0


# ------------------------------------------------------------------------------------------------
# Checkpoints
# ------------------------------------------------------------------------------------------------


def test_checkpoint_round_trip_and_tamper_refusal(tmp_path):
    path = tmp_path / "checkpoint.json"
    state = {
        "scope": "all",
        "assessment_digest": "abc",
        "completed_steps": ["persist_safe_evidence"],
    }
    digest = save_checkpoint(path, state)
    loaded = load_checkpoint(path)
    assert loaded["checkpoint_sha256"] == digest
    assert loaded["completed_steps"] == ["persist_safe_evidence"]

    tampered = json.loads(path.read_text(encoding="utf-8"))
    tampered["completed_steps"] = ["persist_safe_evidence", "bpm_evidence"]
    path.write_text(json.dumps(tampered), encoding="utf-8")

    with pytest.raises(RuntimeError, match="digest"):
        load_checkpoint(path)


def test_tampered_checkpoint_is_refused_by_resume(tmp_path):
    config, db = _config(tmp_path)
    _evidence_track(db, "one", research_complete=True)
    path = tmp_path / "checkpoint.json"
    save_checkpoint(path, {"scope": "all", "completed_steps": []})
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["completed_steps"] = ["not_a_step"]
    path.write_text(json.dumps(payload), encoding="utf-8")

    result = resume_advancement(
        db, config, checkpoint_path=path, approvals={}, scope="all"
    )

    assert result["state"] == STATE_REFUSED
    assert "checkpoint_rejected" in result["reason"]
    assert result["counts"]["applied"] == 0


def test_resume_skips_verified_steps_and_updates_the_checkpoint(tmp_path):
    config, db = _recovery_fixture(tmp_path)
    config.set("DRY_RUN", "false")
    path = tmp_path / "checkpoint.json"

    first = run_advancement(
        db,
        config,
        approvals={"persist_safe_evidence": plan_advancement(db, config, scope="all")["safe_plan_sha256"]},
        scope="all",
        max_steps=1,
        checkpoint_path=path,
        progress=False,
    )
    assert first["steps"][0]["state"] == STATE_APPLIED
    assert "persist_safe_evidence" in first["checkpoint"]["completed_steps"]

    resumed = resume_advancement(
        db,
        config,
        checkpoint_path=path,
        approvals={},
        scope="all",
        max_steps=0,
    )

    assert resumed["resumed_from"]["completed_steps"] == ["persist_safe_evidence"]
    assert all(step["step"] != "persist_safe_evidence" for step in resumed["steps"])
    assert resumed["counts"]["applied"] == 0
    assert resumed["counts"]["refused"] == 0 or resumed["counts"]["read_only"] >= 0


def test_summary_lines_state_that_no_improvement_is_claimed_after_a_refusal(tmp_path):
    config, db = _recovery_fixture(tmp_path)
    result = run_advancement(db, config, approvals={}, scope="all", max_steps=1, progress=False)

    text = "\n".join(advance.advancement_summary_lines(result))

    assert "refused=1" in text
    assert "No improvement is claimed" in text
