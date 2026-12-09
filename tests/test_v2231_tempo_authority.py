"""v2.2.3.1 tempo audit vs durable BPM decision reconciliation.

The full-library preview proposed BPM values that agreed with 706 stored decisions and disagreed
with six. The audit could describe the tempo but could not say whether its own result agreed with
the durable record, so a dashboard decision state and the audit could diverge without any report of
it. These production-shaped fixtures pin the reconciliation contract:

* every item carries ``durable_bpm``, ``durable_state``, ``durable_level``, ``decision_agrees`` and
  ``decision_conflict``;
* a stored BPM that differs from the audited/recommended integer is a conflict, never an agreement;
* a stored BPM whose audit action is not ``keep`` is still a conflict, so an unresolved tempo
  question can never be presented as settled;
* the report summary counts durable decisions, agreements and conflicts without changing existing
  keys or the read-only behaviour.
"""
from __future__ import annotations

import pytest

from musicvault.config import Config
from musicvault.core.acoustic import ACOUSTIC_ANALYZER_VERSION
from musicvault.core.tempo_audit import (
    VERDICT_HALF,
    audit_bpm_evidence,
    tempo_audit_lines,
    tempo_audit_summary,
)
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata

SOURCE_ROOT = "root_source"
VAULT_ROOT = "root_vault"


def _cfg(tmp_path) -> Config:
    cfg = Config(tmp_path)
    cfg.set("SOURCE_FOLDER_ID", SOURCE_ROOT)
    cfg.set("VAULT_FOLDER_ID", VAULT_ROOT)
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


def _track(db: Database, fid: str, *, title: str = "Track", version: str = "v1") -> None:
    db.save_track(
        Track(
            fid,
            f"Da Tweekaz - {title}.flac",
            is_live_source=True,
            metadata=TrackMetadata(
                version=version,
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
            "UPDATE tracks SET hydration_status='success', hydration_version=?, "
            "hydration_method='embedded_ranged', hydration_attempts=1 WHERE file_id=?",
            (version, fid),
        )


def _researched(
    db: Database,
    fid: str,
    *,
    bpm: float | None = None,
    genres=("Hardstyle",),
    provider: str = "MusicBrainz",
    family: str = "musicbrainz",
) -> None:
    db.update_research_result(
        fid,
        "success",
        "v1",
        candidates=[
            Candidate(
                provider,
                "Track",
                ["Da Tweekaz"],
                duration=200.0,
                bpm=bpm,
                genre=list(genres),
                verification="ISRC supported",
                source_family=family,
                content_version="v1",
            )
        ],
        provider_calls={"_meta": {"lookup_complete": True}},
    )


def _analysis(
    db: Database,
    fid: str,
    *,
    bpm: int,
    raw_bpm: float | None = None,
    confidence: str = "HIGH",
    prominence: float = 0.4,
    spread: float = 0.5,
    version: str = "v1",
) -> None:
    db.save_acoustic_analysis(
        {
            "file_id": fid,
            "content_version": version,
            "status": "completed",
            "bpm": bpm,
            "raw_bpm": raw_bpm if raw_bpm is not None else float(bpm),
            "bpm_confidence": confidence,
            "bpm_prominence": prominence,
            "bpm_window_spread": spread,
            "analyzer_version": ACOUSTIC_ANALYZER_VERSION,
        }
    )


def _decision(db: Database, fid: str, value: str, state: str = "MEDIUM_PROVISIONAL") -> None:
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO field_decisions "
            "(file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES (?, 'bpm', ?, 'MEDIUM', ?, 'previous completion decision', '2026-12-01T00:00:00Z')",
            (fid, value, state),
        )


def _item(report: dict, fid: str) -> dict:
    for item in report["items"]:
        if item["file_id"] == fid:
            return item
    raise AssertionError(f"{fid} is not in the exported audit items")


def _conflict_track(db: Database, fid: str, *, durable: str, state: str = "MEDIUM_PROVISIONAL") -> None:
    """A MEDIUM acoustic half-tempo reading with a stored decision at a third value."""
    _track(db, fid, title=f"Conflict {fid}")
    _researched(db, fid, bpm=200.0)  # independent 2x corroboration -> correct_double
    _analysis(db, fid, bpm=100, confidence="MEDIUM")
    _decision(db, fid, durable, state=state)


def _agreeing_track(db: Database, fid: str, *, bpm: int = 160) -> None:
    _track(db, fid, title=f"Agree {fid}")
    _researched(db, fid)
    _analysis(db, fid, bpm=bpm)
    _decision(db, fid, str(bpm))


def test_six_durable_bpm_conflicts_are_never_reported_as_agreement(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    for index in range(6):
        _conflict_track(db, f"conflict{index}", durable="150")
    for index in range(3):
        _agreeing_track(db, f"agree{index}")
    _track(db, "undecided", title="Undecided")
    _researched(db, "undecided")
    _analysis(db, "undecided", bpm=128)

    report = audit_bpm_evidence(db, cfg)
    assert report["tracks"] == 10
    assert report["durable_decisions"] == 9
    assert report["durable_agreements"] == 3
    assert report["decision_conflicts"] == 6

    for index in range(6):
        item = _item(report, f"conflict{index}")
        assert item["durable_bpm"] == 150
        assert item["durable_state"] == "MEDIUM_PROVISIONAL"
        assert item["durable_level"] == "MEDIUM"
        assert item["decision_conflict"] is True
        assert item["decision_agrees"] is False
        # A MEDIUM acoustic half-tempo reading is never a clean keep.
        assert item["action"] != "keep"
        assert VERDICT_HALF in item["verdicts"]
        assert item["action"] == "correct_double"
        assert item["recommendation"]["suggested_bpm"] == 200

    for index in range(3):
        item = _item(report, f"agree{index}")
        assert item["durable_bpm"] == 160
        assert item["decision_agrees"] is True
        assert item["decision_conflict"] is False
        assert item["action"] == "keep"

    undecided = _item(report, "undecided")
    assert undecided["durable_bpm"] is None
    assert undecided["durable_state"] == ""
    assert undecided["decision_agrees"] is False
    assert undecided["decision_conflict"] is False

    # Integer BPM output is preserved for every audited and recommended value.
    assert report["integer_bpm"]["all_written_values_integer"] is True
    assert all(
        isinstance(item["recommendation"].get("suggested_bpm"), (int, type(None)))
        for item in report["items"]
    )


def test_a_matching_value_with_an_unresolved_audit_is_still_a_conflict(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "weak", title="Weak")
    _researched(db, "weak")
    _analysis(db, "weak", bpm=150, confidence="LOW", prominence=0.05, spread=9.0)
    _decision(db, "weak", "150")

    item = _item(audit_bpm_evidence(db, cfg), "weak")
    assert item["durable_bpm"] == 150
    assert item["action"] == "review"
    assert item["decision_conflict"] is True
    assert item["decision_agrees"] is False


def test_the_audit_report_states_durable_reconciliation_without_writes(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _conflict_track(db, "f1", durable="150", state="HIGH_LOCKED")
    _agreeing_track(db, "f2")
    before = db.get_acoustic_analysis("f1")
    with db._get_connection() as conn:
        decisions_before = conn.execute(
            "SELECT file_id, field_name, value, level, state FROM field_decisions ORDER BY file_id"
        ).fetchall()

    report = audit_bpm_evidence(db, cfg)
    summary = tempo_audit_summary(report)

    # Existing keys are unchanged; the reconciliation keys are additive.
    assert report["read_only"] is True and report["writes"] == 0
    for key in ("version", "scope", "tracks", "tracks_with_bpm", "distribution", "verdicts"):
        assert key in report
    assert summary["durable_decisions"] == 2
    assert summary["durable_agreements"] == 1
    assert summary["decision_conflicts"] == 1
    assert "items" not in summary
    assert report["audit_sha256"] == audit_bpm_evidence(db, cfg)["audit_sha256"]

    assert db.get_acoustic_analysis("f1") == before
    with db._get_connection() as conn:
        decisions_after = conn.execute(
            "SELECT file_id, field_name, value, level, state FROM field_decisions ORDER BY file_id"
        ).fetchall()
    assert [tuple(row) for row in decisions_after] == [tuple(row) for row in decisions_before]

    lines = tempo_audit_lines(report)
    assert any(line.startswith("Durable BPM decisions: 2 | agrees 1 | conflicts 1") for line in lines)
    assert "No value was written by this audit." in lines


def test_a_locked_decision_state_is_surfaced_with_the_audit_result(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _conflict_track(db, "locked", durable="150", state="HIGH_LOCKED")

    item = _item(audit_bpm_evidence(db, cfg), "locked")
    assert item["durable_state"] == "HIGH_LOCKED"
    assert item["durable_bpm"] == 150
    assert item["decision_conflict"] is True


@pytest.mark.parametrize("durable_state", ["MEDIUM_PROVISIONAL", "HIGH_LOCKED", "USER_LOCKED"])
def test_no_durable_state_can_turn_a_tempo_conflict_into_an_agreement(tmp_path, durable_state):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _conflict_track(db, "f1", durable="150", state=durable_state)

    item = _item(audit_bpm_evidence(db, cfg), "f1")
    assert item["decision_conflict"] is True
    assert item["decision_agrees"] is False
