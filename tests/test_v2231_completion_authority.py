"""v2.2.3.1 production findings — the completion dashboard must name the durable authority.

The full Master Sheet preview proposed 712 MEDIUM BPM writes and six of them disagreed with a
decision the dashboard had already recorded. The dashboard, the Sheet planner and the tempo audit
therefore have to read *one* authority: the persisted ``field_decisions`` / ``manual_field_locks``
row (plus unresolved ``metadata_conflicts``), never a resolver result or the Sheet cell.

These tests are shaped like that preview: a durable BPM decision that conflicts with a newer
acoustic candidate, durable decisions that already match, manual locks, and one unresolved conflict.
They also prove the whole report is read-only.
"""
from __future__ import annotations

import sqlite3

from musicvault.config import Config
from musicvault.core.acoustic import ACOUSTIC_ANALYZER_VERSION
from musicvault.core.completion import (
    _load_field_authority,
    build_completion_report,
    completion_summary_lines,
)
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata


def _setup(tmp_path):
    config = Config(tmp_path)
    config.set("SOURCE_FOLDER_ID", "root_source")
    config.set("VAULT_FOLDER_ID", "root_vault")
    return config, Database(config.db_path)


def _membership(db: Database, fid: str) -> None:
    with db._get_connection() as conn, conn:
        conn.execute(
            """
            INSERT INTO root_membership(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous)
            VALUES ('source', 'root_source', ?, 'root_source', '["x"]', 1, 0)
            ON CONFLICT(role, root_id, file_id) DO NOTHING
            """,
            (fid,),
        )


def _track(db: Database, fid: str, *, acoustic_bpm: float = 155.0) -> None:
    db.save_track(
        Track(
            file_id=fid,
            name=f"Da Tweekaz - Production {fid}.flac",
            metadata=TrackMetadata(
                version="v1",
                artist="Da Tweekaz",
                title=f"Production {fid}",
                duration=200.0,
                identity_origin="embedded",
                identity_confidence="verified_embedded",
            ),
            is_live_source=True,
        )
    )
    _membership(db, fid)
    db.save_candidates(
        fid,
        [
            Candidate(
                provider="Local Acoustic DSP",
                title=f"Production {fid}",
                artists=["Da Tweekaz"],
                duration=200.0,
                bpm=acoustic_bpm,
                genre=["Hardstyle", "Rawstyle"],
                verification="own_file",
                match_confidence="exact",
                source_family="local_acoustic",
                genre_evidence_kind="recording_specific",
                content_version="v1",
                source_metadata={
                    "analyzer_version": ACOUSTIC_ANALYZER_VERSION,
                    "bpm_confidence": "MEDIUM",
                    "key_confidence": "MEDIUM",
                },
            )
        ],
        "v1",
    )


def _decision(db: Database, fid: str, field: str, value: str, *, level: str, state: str) -> None:
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO field_decisions "
            "(file_id, field_name, value, level, state, reason, updated_utc) VALUES (?,?,?,?,?,?,?)",
            (fid, field, value, level, state, "durable decision recorded earlier", "2026-12-01T00:00:00Z"),
        )


def _counts(db: Database) -> dict:
    tables = (
        "tracks",
        "candidates",
        "field_decisions",
        "manual_field_locks",
        "metadata_conflicts",
        "audit_log",
        "evidence_history",
    )
    out = {}
    with db._get_connection() as conn:
        for table in tables:
            try:
                out[table] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            except sqlite3.Error:
                out[table] = -1
    return out


def _seeded_library(tmp_path):
    config, db = _setup(tmp_path)
    ids = [f"f{index:02d}" for index in range(12)]
    for fid in ids:
        _track(db, fid)
    # Six rows whose durable BPM decision (150) disagrees with the newer acoustic candidate (155).
    # This is the production shape behind "six BPM proposals conflict with the earlier decision state".
    for fid in ids[:6]:
        _decision(db, fid, "bpm", "150", level="MEDIUM", state="CONFLICT_REVIEW")
    # Three rows whose durable BPM value already equals the new candidate: existing metadata, not new.
    for fid in ids[6:9]:
        _decision(db, fid, "bpm", "155", level="MEDIUM", state="MEDIUM_PROVISIONAL")
    # Two manual locks (a parent genre and a key) and one unresolved metadata conflict.
    db.set_manual_field_lock(ids[9], "genre", "Hardstyle", source="user", note="operator choice")
    db.set_manual_field_lock(ids[10], "key", "8A", source="user", note="operator choice")
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT INTO metadata_conflicts "
            "(file_id, field_name, existing_value, incoming_value, existing_source, incoming_source, "
            "version, created_utc, resolved) VALUES (?,?,?,?,?,?,?,?,0)",
            (ids[11], "bpm", "140", "150", "field_decisions", "local_acoustic", "v1", "2026-12-01T00:00:00Z"),
        )
    return config, db, ids


def test_field_authority_reports_durable_counts_per_field(tmp_path):
    config, db, ids = _seeded_library(tmp_path)

    report = build_completion_report(db, config, include_records=False)
    authority = report["field_authority"]

    assert authority["read_only"] is True
    assert authority["denominator"] == len(ids)
    assert authority["note"].startswith("The decision state is the durable")
    assert "not a resolver result" in authority["note"]
    assert authority["reconciles"] is True

    bpm = authority["fields"]["bpm"]
    assert bpm["durable_resolved"] == 3          # f06-f08: durable value, settled state
    assert bpm["already_populated_in_database"] == 9  # six disputed + three settled
    assert bpm["durable_conflict_review"] == 6   # the six production conflicts
    assert bpm["unresolved_conflicts"] == 1      # one open metadata_conflicts row
    assert bpm["unresolved_without_durable_value"] == 9
    assert bpm["reconciles"] is True
    assert bpm["percent_durable_resolved"] == 25.0

    assert authority["fields"]["genre"]["manual_locked"] == 1
    assert authority["fields"]["key"]["manual_locked"] == 1
    assert authority["unresolved_conflicts_total"] == 1
    # A manual lock is authority, but it is not a resolver claim, so it is not double-counted.
    assert authority["fields"]["genre"]["durable_resolved"] == 0


def test_dashboard_explains_why_no_key_or_genre_write_is_proposed(tmp_path):
    config, db, _ids = _seeded_library(tmp_path)
    report = build_completion_report(db, config, include_records=False)
    authority = report["field_authority"]["fields"]

    # No durable key/genre decision is stored at all: any Sheet key/genre proposal is either new
    # evidence or a manual lock, never an "already resolved" transfer.
    for field in ("key", "genre", "subgenre"):
        assert authority[field]["durable_resolved"] == 0
        assert authority[field]["already_populated_in_database"] == 0
    # BPM is the opposite: most of the library already holds a durable BPM value.
    assert authority["bpm"]["already_populated_in_database"] == 9


def test_completion_report_never_writes_to_the_database(tmp_path):
    config, db, _ids = _seeded_library(tmp_path)
    before = _counts(db)

    report = build_completion_report(db, config, include_records=True)

    after = _counts(db)
    assert before == after
    assert report["safety"]["no_database_writes"] is True
    assert report["mutations_performed"] is False
    with db._get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM field_decisions WHERE reason LIKE 'dashboard%'").fetchone()[0] == 0


def test_summary_lines_carry_the_authority_counts(tmp_path):
    config, db, _ids = _seeded_library(tmp_path)
    report = build_completion_report(db, config, include_records=False)
    lines = completion_summary_lines(report)

    authority_lines = [line for line in lines if line.startswith("Authority: ")]
    assert len(authority_lines) == 1
    line = authority_lines[0]
    assert "BPM 3 durable" in line
    assert "Key 0 durable" in line
    assert "Parent genre 0 durable" in line
    assert "Subgenre 0 durable" in line
    assert "1 unresolved conflict cell(s)" in line
    # Existing lines keep their exact shape.
    assert any(line.startswith("Fields: ") for line in lines)
    assert any(line.startswith("Holds: ") for line in lines)


class _BrokenDb:
    def _get_connection(self):
        raise sqlite3.OperationalError("no such table: field_decisions")


def test_missing_authority_tables_degrade_to_empty():
    decisions, conflicts = _load_field_authority(_BrokenDb(), ["f1", "f2"])
    assert decisions == {}
    assert conflicts == {}


def test_authority_lookup_chunks_past_the_sqlite_parameter_limit(tmp_path):
    config, db = _setup(tmp_path)
    ids = [f"f{index:04d}" for index in range(900)]
    for fid in ids:
        db.save_track(Track(fid, f"{fid}.flac", is_live_source=True, metadata=TrackMetadata(version="v1")))
    _decision(db, ids[0], "bpm", "150", level="HIGH", state="HIGH_LOCKED")
    _decision(db, ids[-1], "key", "8A", level="HIGH", state="HIGH_LOCKED")

    decisions, _conflicts = _load_field_authority(db, ids)
    assert len(decisions) == 2
    assert decisions[ids[0]]["bpm"]["state"] == "HIGH_LOCKED"
    assert decisions[ids[-1]]["key"]["value"] == "8A"
