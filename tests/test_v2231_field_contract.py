"""v2.2.3.1 production-shape regressions for the shared field eligibility contract.

The full Master Sheet preview proposed 712 BPM writes, six of which contradicted the completion
dashboard's decision state and 706 of which repeated a value the database had already resolved. The
planner only read the Sheet row, so a durable decision, a manual lock and a recorded conflict were
invisible to it. These tests pin the contract that now decides every field.
"""
from __future__ import annotations

import pytest

from musicvault.config import Config
from musicvault.core.artist_rules import ensure_default_artist_rules
from musicvault.core.field_contract import (
    CATEGORY_CONFIDENCE_UPGRADE,
    CATEGORY_CORRECTION,
    CATEGORY_EXISTING_TRANSFERRED,
    CATEGORY_NEWLY_RESOLVED,
    HOLD_DURABLE_CONFLICT,
    HOLD_MANUAL_LOCK,
    HOLD_METADATA_CONFLICT,
    HOLD_RECORDING_IDENTITY,
    HOLD_TEMPO_CONFLICT,
    evaluate_change,
    load_field_authority,
)
from musicvault.core.master_sheets import build_master_sheet_plan
from musicvault.core.sheets_sync import build_tracks_write_preview
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata
from musicvault.services.sheets import validate_and_index_tracks_sheet
from .test_v207_sheets_pilot import HEADERS, _sheet_rows

ARTIST = "Da Tweekaz"
TITLE = "Wolves"


def _setup(tmp_path, monkeypatch) -> tuple[Config, Database]:
    monkeypatch.setenv("MUSICVAULT_CONFIG_DIR", str(tmp_path))
    cfg = Config(tmp_path)
    cfg.set("SHEET_ID", "sheet_contract_1")
    db = Database(cfg.db_path)
    ensure_default_artist_rules(db)
    return cfg, db


def _track(db: Database, fid: str, *, artist: str = ARTIST, title: str = TITLE) -> Track:
    track = Track(
        fid,
        f"{artist or 'Unknown'} - {title or 'Unknown'}.flac",
        is_live_source=True,
        metadata=TrackMetadata(
            version="v1",
            artist=artist,
            title=title,
            duration=200.0,
            identity_origin="embedded",
        ),
    )
    db.save_track(track)
    return track


def _acoustic(
    db: Database,
    fid: str,
    *,
    bpm: float | None = 174.0,
    key: str | None = "8A",
    analyzer_version: str = "2.2.0",
    confidence: str = "MEDIUM",
    raw_bpm: float | None = None,
) -> None:
    metadata = {
        "analyzer_version": analyzer_version,
        "bpm_confidence": confidence,
        "key_confidence": confidence if key else "",
    }
    db.save_candidates(
        fid,
        [
            Candidate(
                provider="Local Acoustic DSP",
                title=TITLE,
                artists=[ARTIST],
                duration=200.0,
                bpm=bpm,
                key=key,
                verification="Duration supported",
                source_family="local_acoustic",
                content_version="v1",
                match_confidence="exact",
                source_metadata=metadata,
            )
        ],
        content_version="v1",
    )
    if bpm is not None:
        with db._get_connection() as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO acoustic_analyses "
                "(file_id, content_version, status, raw_bpm, bpm, bpm_confidence, "
                "bpm_prominence, bpm_window_spread, analyzer_version) "
                "VALUES (?, 'v1', 'completed', ?, ?, ?, 0.55, 1.0, ?)",
                (fid, float(raw_bpm if raw_bpm is not None else bpm), int(round(bpm)), confidence, analyzer_version),
            )


def _decision(db: Database, fid: str, field: str, value: object, *, level: str, state: str) -> None:
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO field_decisions "
            "(file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES (?, ?, ?, ?, ?, 'seeded', '2026-12-09T00:00:00Z')",
            (fid, field, str(value), level, state),
        )


def _conflict(db: Database, fid: str, field: str, existing: object, incoming: object) -> None:
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT INTO metadata_conflicts "
            "(file_id, field_name, existing_value, incoming_value, existing_source, "
            "incoming_source, version, created_utc, resolved) "
            "VALUES (?, ?, ?, ?, 'embedded', 'catalogue', 'v1', '2026-12-09T00:00:00Z', 0)",
            (fid, field, str(existing), str(incoming)),
        )


def _preview(cfg: Config, db: Database, rows: list[list[str]], entries: list[tuple[int, str, str]]):
    index = validate_and_index_tracks_sheet(HEADERS, rows)
    raw = {row_num: rows[i] for i, (row_num, _fid, _name) in enumerate(entries)}
    return build_tracks_write_preview(
        db, cfg, index, raw_rows_by_num=raw, max_row_updates=50
    )


def _fields(preview, fid: str) -> dict:
    for item in preview["proposed_row_updates"]:
        if item["file_id"] == fid:
            return {change["field"]: change for change in item["field_changes"]}
    return {}


def _blocked(preview, field: str) -> dict:
    bucket = preview["summary"]["field_outcomes"][field]["blocked"]
    return {name: count for name, count in bucket.items() if count}


def test_existing_resolved_bpm_is_transferred_and_not_counted_as_new(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = []
    for index in range(3):
        fid = f"fid_transfer_{index}"
        _track(db, fid, title=f"Wolves {index}")
        _acoustic(db, fid, bpm=174.0, key=None)
        _decision(db, fid, "bpm", 174, level="HIGH", state="HIGH_LOCKED")
        entries.append((index + 2, fid, f"{ARTIST} - Wolves {index}.flac"))
    rows = _sheet_rows(entries)

    preview = _preview(cfg, db, rows, entries)

    for _row_num, fid, _name in entries:
        assert _fields(preview, fid)["bpm"]["after"] == "174"
        assert _fields(preview, fid)["bpm"]["confidence"] == "HIGH"
        assert _fields(preview, fid)["bpm"]["decision_state"] == "HIGH_LOCKED"
    summary = preview["summary"]
    assert summary["existing_metadata_transferred"] == 3
    assert summary["newly_resolved_metadata"] == 0
    assert summary["write_categories"][CATEGORY_EXISTING_TRANSFERRED] == 3
    assert summary["authority_held_fields"] == 0


def test_a_conflicting_durable_bpm_holds_the_new_proposal(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    fid = "fid_conflict_1"
    _track(db, fid)
    _acoustic(db, fid, bpm=140.0, key=None)
    _decision(db, fid, "bpm", 150, level="MEDIUM", state="MEDIUM_PROVISIONAL")
    entries = [(2, fid, f"{ARTIST} - {TITLE}.flac")]
    rows = _sheet_rows(entries)

    preview = _preview(cfg, db, rows, entries)

    assert "bpm" not in _fields(preview, fid)
    assert preview["summary"]["authority_held_by_reason"][HOLD_DURABLE_CONFLICT] == 1
    assert _blocked(preview, "bpm")[HOLD_DURABLE_CONFLICT] == 1
    held = preview["authority_held"][0]
    assert held["file_id"] == fid
    assert held["durable_value"] == "150"
    assert held["durable_state"] == "MEDIUM_PROVISIONAL"
    assert held["proposed"] == "140"
    assert preview["summary"]["eligible_row_updates"] == 0


def test_manual_lock_holds_a_differing_bpm(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    fid = "fid_lock_1"
    _track(db, fid)
    _acoustic(db, fid, bpm=140.0)
    db.set_manual_field_lock(fid, "bpm", "150", source="manual")
    entries = [(2, fid, f"{ARTIST} - {TITLE}.flac")]

    preview = _preview(cfg, db, _sheet_rows(entries), entries)

    assert "bpm" not in _fields(preview, fid)
    assert preview["summary"]["authority_held_by_reason"][HOLD_MANUAL_LOCK] == 1


def test_unresolved_metadata_conflict_holds_a_bpm(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    fid = "fid_conflict_row_1"
    _track(db, fid)
    _acoustic(db, fid, bpm=174.0)
    _conflict(db, fid, "bpm", 174, 150)
    entries = [(2, fid, f"{ARTIST} - {TITLE}.flac")]

    preview = _preview(cfg, db, _sheet_rows(entries), entries)

    assert "bpm" not in _fields(preview, fid)
    assert preview["summary"]["authority_held_by_reason"][HOLD_METADATA_CONFLICT] == 1


def test_medium_acoustic_tempo_conflict_is_held(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    fid = "fid_tempo_1"
    _track(db, fid)
    # Stored 175 but the raw measurement is 174.6: the tempo audit returns "review", never "keep".
    _acoustic(db, fid, bpm=175.0, raw_bpm=174.4, confidence="MEDIUM", key=None)
    entries = [(2, fid, f"{ARTIST} - {TITLE}.flac")]

    preview = _preview(cfg, db, _sheet_rows(entries), entries)

    assert "bpm" not in _fields(preview, fid)
    assert preview["summary"]["authority_held_by_reason"][HOLD_TEMPO_CONFLICT] == 1
    detail = preview["authority_held"][0]["reason"]
    assert "tempo" in detail.lower()


def test_medium_acoustic_without_identity_is_held(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    fid = "fid_no_identity_1"
    _track(db, fid, artist="", title="")
    _acoustic(db, fid, bpm=174.0, key=None)
    entries = [(2, fid, "Unknown - Unknown.flac")]

    preview = _preview(cfg, db, _sheet_rows(entries), entries)

    assert "bpm" not in _fields(preview, fid)
    assert preview["summary"]["authority_held_by_reason"][HOLD_RECORDING_IDENTITY] == 1


def test_stale_acoustic_key_is_skipped_while_its_bpm_survives(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    fid = "fid_v207_1"
    _track(db, fid)
    _acoustic(db, fid, bpm=174.0, key="8A", analyzer_version="2.0.7")
    entries = [(2, fid, f"{ARTIST} - {TITLE}.flac")]

    preview = _preview(cfg, db, _sheet_rows(entries), entries)

    changes = _fields(preview, fid)
    assert changes["bpm"]["after"] == "174"
    assert "key" not in changes
    assert preview["summary"]["stale_acoustic_key_fields_skipped"] == 1
    # The key is skipped evidence, not a durable hold: it is reported separately.
    assert preview["summary"]["authority_held_by_reason"][HOLD_DURABLE_CONFLICT] == 0


def test_a_populated_key_is_reported_as_already_in_sheet_not_blocked(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    fid = "fid_populated_1"
    _track(db, fid)
    _acoustic(db, fid, bpm=174.0, key="8A")
    entries = [(2, fid, f"{ARTIST} - {TITLE}.flac")]
    rows = _sheet_rows(entries)
    rows[0][5] = "8A"  # Key column already holds a value.

    preview = _preview(cfg, db, rows, entries)

    key_outcomes = preview["summary"]["field_outcomes"]["key"]
    assert key_outcomes["sheet_populated"] == 1
    assert key_outcomes["blocked"] == {}
    assert key_outcomes["proposed"] == 0
    assert "key" not in _fields(preview, fid)


def test_a_low_durable_level_is_a_confidence_upgrade(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    fid = "fid_upgrade_1"
    _track(db, fid)
    _acoustic(db, fid, bpm=174.0)
    _decision(db, fid, "bpm", 174, level="LOW", state="ACCEPTED")
    entries = [(2, fid, f"{ARTIST} - {TITLE}.flac")]

    preview = _preview(cfg, db, _sheet_rows(entries), entries)

    assert preview["summary"]["confidence_upgrades"] == 1
    assert preview["summary"]["write_categories"][CATEGORY_CONFIDENCE_UPGRADE] == 1
    assert preview["summary"]["existing_metadata_transferred"] == 0


def test_a_placeholder_genre_write_is_a_correction(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    fid = "fid_correction_1"
    _track(db, fid, artist="Headhunterz", title="Dragonborn")
    db.save_candidates(
        fid,
        [
            Candidate(
                provider="MusicBrainz",
                title="Dragonborn",
                artists=["Headhunterz"],
                duration=200.0,
                genre=["Hardstyle"],
                verification="Duration supported",
                source_family="musicbrainz",
                genre_evidence_kind="recording_specific",
                content_version="v1",
            )
        ],
        content_version="v1",
    )
    entries = [(2, fid, "Headhunterz - Dragonborn.flac")]

    preview = _preview(cfg, db, _sheet_rows(entries), entries)

    assert _fields(preview, fid)["genre"]["after"] == "Hardstyle"
    assert preview["summary"]["corrections"] == 1
    assert preview["summary"]["write_categories"][CATEGORY_CORRECTION] == 1


def test_a_first_time_value_is_newly_resolved(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    fid = "fid_new_1"
    _track(db, fid)
    _acoustic(db, fid, bpm=174.0, key=None)
    entries = [(2, fid, f"{ARTIST} - {TITLE}.flac")]

    preview = _preview(cfg, db, _sheet_rows(entries), entries)

    assert preview["summary"]["write_categories"][CATEGORY_NEWLY_RESOLVED] == 1
    assert preview["summary"]["existing_metadata_transferred"] == 0


def test_terms_held_candidates_are_split_by_family(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    fid = "fid_terms_audio_1"
    _track(db, fid, artist="Headhunterz", title="Dragonborn")
    db.save_candidates(
        fid,
        [
            Candidate(
                provider="AudioMeta",
                title="Dragonborn",
                artists=["Headhunterz"],
                duration=200.0,
                bpm=150.0,
                key="8A",
                genre=["Hardstyle"],
                verification="Duration supported",
                source_family="audiometa",
                genre_evidence_kind="recording_specific",
                content_version="v1",
            )
        ],
        content_version="v1",
    )
    entries = [(2, fid, "Headhunterz - Dragonborn.flac")]

    preview = _preview(cfg, db, _sheet_rows(entries), entries)

    summary = preview["summary"]
    assert summary["terms_held_by_family"].get("audiometa", 0) >= 1
    assert summary["terms_held_field_candidates_count"] >= 1
    assert _blocked(preview, "genre").get("provider_terms_not_cleared", 0) >= 1


def test_the_preview_is_read_only_and_keeps_integer_bpm(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    fid = "fid_readonly_1"
    _track(db, fid)
    _acoustic(db, fid, bpm=174.4)  # A fractional measurement must still write an integer.
    _decision(db, fid, "bpm", 174, level="MEDIUM", state="MEDIUM_PROVISIONAL")
    entries = [(2, fid, f"{ARTIST} - {TITLE}.flac")]
    with db._get_connection() as conn:
        before = {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in (
                "tracks",
                "candidates",
                "field_decisions",
                "manual_field_locks",
                "metadata_conflicts",
                "acoustic_analyses",
            )
        }

    preview = _preview(cfg, db, _sheet_rows(entries), entries)

    assert _fields(preview, fid)["bpm"]["after"] == "174"
    assert "." not in _fields(preview, fid)["bpm"]["after"]
    with db._get_connection() as conn:
        after = {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in before
        }
    assert after == before


def test_master_plan_carries_the_five_outcome_buckets(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = []
    for index in range(2):
        fid = f"fid_master_{index}"
        _track(db, fid, title=f"Wolves {index}")
        _acoustic(db, fid, bpm=174.0, key=None)
        entries.append((index + 2, fid, f"{ARTIST} - Wolves {index}.flac"))
    _decision(db, entries[0][1], "bpm", 174, level="HIGH", state="HIGH_LOCKED")
    rows = _sheet_rows(entries)
    index = validate_and_index_tracks_sheet(HEADERS, rows)
    raw = {row_num: rows[i] for i, (row_num, _fid, _name) in enumerate(entries)}

    plan = build_master_sheet_plan(
        db, cfg, index, fields="core", raw_rows_by_num=raw
    )

    outcomes = plan["outcomes"]
    assert outcomes["field_contract_version"]
    assert outcomes["existing_metadata_transferred"] == 1
    assert outcomes["newly_resolved_metadata"] == 1
    assert outcomes["confidence_upgrades"] == 0
    assert outcomes["corrections"] == 0
    assert outcomes["supporting_review_cells"] == plan["review_cell_writes"]
    assert plan["plan_sha256"]
    assert plan["metadata_field_writes"] == 2
    from musicvault.core.master_sheets import summarize_master_sheet_plan

    summary = summarize_master_sheet_plan(plan)
    assert summary["outcomes"]["existing_metadata_transferred"] == 1
    assert summary["outcomes"]["supporting_review_cells"] == summary["review_cells"]


def test_master_plan_prints_the_five_outcomes_and_per_field_reasons(tmp_path, monkeypatch, capsys):
    from musicvault.cli import v223

    cfg, db = _setup(tmp_path, monkeypatch)
    fid = "fid_print_1"
    _track(db, fid)
    _acoustic(db, fid, bpm=174.0, key=None)
    _decision(db, fid, "bpm", 150, level="MEDIUM", state="MEDIUM_PROVISIONAL")
    entries = [(2, fid, f"{ARTIST} - {TITLE}.flac")]
    rows = _sheet_rows(entries)
    index = validate_and_index_tracks_sheet(HEADERS, rows)
    raw = {2: rows[0]}
    monkeypatch.setattr(v223, "_resolve_sheets", lambda config, override=None: object())
    monkeypatch.setattr(
        v223, "_read_tracks_sheet", lambda config, sheets: {"index": index, "raw_by_num": raw}
    )

    plan = v223.run_master_sheet_plan(cfg, db, fields="core")

    out = capsys.readouterr().out
    assert "Metadata outcomes:" in out
    assert "Existing metadata transferred: 0" in out
    assert "Newly resolved metadata:       0" in out
    assert "Confidence upgrades:           0" in out
    assert "Corrections:                   0" in out
    assert "Held by durable authority:     1 (durable_conflict=1)" in out
    assert "bpm" in out and "already in Sheet 0" in out
    assert plan["outcomes"]["authority_held_by_reason"]["durable_conflict"] == 1


def test_the_contract_api_returns_one_canonical_code_per_hold():
    proposal = {
        "genre": "Hardstyle",
        "subgenre": "",
        "recording_identity_confidence": "MEDIUM",
        "recording_identity_sources": ["musicbrainz"],
    }
    write = evaluate_change(
        "bpm",
        before="",
        after=174,
        level="MEDIUM",
        provenance=["local_acoustic"],
        proposal=proposal,
        decision={"value": "174", "level": "LOW", "state": "ACCEPTED"},
        acoustic_row={"bpm": 174.0, "raw_bpm": 174.0, "confidence": "MEDIUM"},
        candidate_bpms=[{"family": "local_acoustic", "bpm": 174.0}],
    )
    assert write["outcome"] == "write"
    assert write["category"] == CATEGORY_CONFIDENCE_UPGRADE

    held = evaluate_change(
        "bpm",
        before="",
        after=140,
        level="MEDIUM",
        provenance=["local_acoustic"],
        proposal=proposal,
        decision={"value": "150", "level": "MEDIUM", "state": "MEDIUM_PROVISIONAL"},
    )
    assert held["outcome"] == "hold"
    assert held["code"] == HOLD_DURABLE_CONFLICT
    assert "150" in held["reason"]


def test_authority_load_is_chunked_and_read_only(tmp_path, monkeypatch):
    _cfg, db = _setup(tmp_path, monkeypatch)
    ids = []
    for index in range(5):
        fid = f"fid_authority_{index}"
        _track(db, fid, title=f"Wolves {index}")
        _decision(db, fid, "bpm", 174, level="HIGH", state="HIGH_LOCKED")
        _conflict(db, fid, "key", "8A", "9A")
        ids.append(fid)

    authority = load_field_authority(db, ids)

    assert authority["version"]
    assert set(authority["decisions"]) == set(ids)
    assert authority["decisions"][ids[0]]["bpm"]["state"] == "HIGH_LOCKED"
    assert len(authority["conflicts"][ids[0]]["key"]) == 1
    assert load_field_authority(db, [])["decisions"] == {}
