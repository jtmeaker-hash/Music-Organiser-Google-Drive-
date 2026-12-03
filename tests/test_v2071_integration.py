"""
v2.0.7.1 production integration patch tests (no network, no real Google clients).

Covers the five integration stages:

* exact ``--file-id`` selection before the row cap, with digest-bound scope and fail-closed input;
* final (genre, subgenre) taxonomy-pair validation that holds contradictory pairs;
* verified Drive moves updating local membership by stable file ID, with idempotent repair and
  rollback convergence, without touching research/hydration evidence;
* a catalogue-only pilot that excludes acoustic evidence and reports explicit gates;
* read-only ID-set and already-correct reconciliation diagnostics.
"""
import json

import pytest

from musicvault.__main__ import build_parser
from musicvault.config import Config
from musicvault.core.acoustic import ACOUSTIC_ANALYZER_VERSION
from musicvault.core.artist_rules import ensure_default_artist_rules
from musicvault.core.drive_moves import (
    build_move_plan,
    build_rollback_plan,
    execute_move_plan,
    repair_local_membership,
    rollback_move_plan,
)
from musicvault.core.genre import validate_effective_pair
from musicvault.core.pilot_reconcile import reconcile_id_sets, reconcile_pilot
from musicvault.core.rules import planned_row
from musicvault.core.sheets_sync import (
    _compute_preview_sha256,
    _preview_scope,
    build_tracks_write_preview,
    execute_approved_tracks_writes,
)
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata
from musicvault.services.sheets import validate_and_index_tracks_sheet
from tests.test_v207_drive_moves import FakeDrive
from tests.test_v207_sheets_pilot import HEADERS, FakeTracksSheet


# --------------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------------

def _cfg(tmp_path):
    cfg = Config(tmp_path)
    cfg.set("SHEET_ID", "sheet_v2071")
    return cfg


def _db(cfg):
    db = Database(cfg.db_path)
    ensure_default_artist_rules(db)
    return db


def _row(fid, name="Artist - Title.flac", genre="Unclassified", subgenre="Needs Review"):
    row = [""] * len(HEADERS)
    row[0] = name
    row[1] = "Unsorted"
    row[2] = genre
    row[3] = subgenre
    row[8] = "FLAC"
    row[14] = fid
    return row


def _index(rows):
    return validate_and_index_tracks_sheet(HEADERS, rows)


def _raw(rows):
    return {idx + 2: list(row) for idx, row in enumerate(rows)}


def _seed_track(db, fid, *, genre=("Hardstyle",), name="Artist - Title.flac", existing_candidates=None):
    db.save_track(
        Track(
            fid,
            name,
            is_live_source=True,
            metadata=TrackMetadata(version="v1", artist="Artist", title="Title", duration=200.0),
        )
    )
    candidates = existing_candidates or [
        Candidate(
            "MusicBrainz",
            "Title",
            ["Artist"],
            duration=200.0,
            genre=list(genre),
            verification="Duration supported",
            source_family="musicbrainz",
        )
    ]
    db.update_research_result(
        fid,
        "success",
        "v1",
        candidates=candidates,
        provider_calls={"_meta": {"lookup_complete": True}},
    )


def _preview(cfg, db, rows, **kwargs):
    return build_tracks_write_preview(
        db,
        cfg,
        _index(rows),
        raw_rows_by_num=_raw(rows),
        **kwargs,
    )


# --------------------------------------------------------------------------------------------
# Stage 1: exact file-id selection
# --------------------------------------------------------------------------------------------

def test_file_id_selection_scopes_before_cap_and_binds_digest(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _seed_track(db, "fid_one", name="Artist - One.flac")
    _seed_track(db, "fid_two", name="Artist - Two.flac")
    rows = [_row("fid_one", "Artist - One.flac"), _row("fid_two", "Artist - Two.flac")]

    preview = _preview(cfg, db, rows, file_ids=["fid_one"], max_row_updates=1)
    selection = preview["selection"]
    assert selection["mode"] == "file_id"
    assert selection["requested_file_ids"] == ["fid_one"]
    assert selection["matched_file_ids"] == ["fid_one"]
    assert selection["planned_file_ids"] == ["fid_one"]
    assert preview["summary"]["eligible_row_updates"] == 1
    assert preview["selected_file_ids"] == ["fid_one"]

    all_preview = _preview(cfg, db, rows, max_row_updates=25)
    assert all_preview["preview_sha256"] != preview["preview_sha256"]
    assert {u["file_id"] for u in all_preview["proposed_row_updates"]} == {"fid_one", "fid_two"}

    sheet = FakeTracksSheet(rows)
    result = execute_approved_tracks_writes(cfg, db, sheet, preview, preview["preview_sha256"])
    assert result["status"] == "applied_verified"
    assert result["rows_updated"] == 1
    assert sheet.cell(2, 2) == "Hardstyle"
    assert sheet.cell(3, 2) == "Unclassified"


def test_file_id_selection_fails_closed_on_empty_unknown_duplicate_or_ambiguous(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _seed_track(db, "fid_one")
    rows = [_row("fid_one"), _row("fid_one", "Artist - Duplicate.flac")]

    with pytest.raises(ValueError, match="at least one"):
        _preview(cfg, db, rows, file_ids=[])
    with pytest.raises(ValueError, match="duplicate"):
        _preview(cfg, db, rows, file_ids=["fid_one", "fid_one"])
    with pytest.raises(ValueError, match="none of the requested"):
        _preview(cfg, db, rows, file_ids=["fid_missing"])
    with pytest.raises(ValueError, match="more than one Tracks row"):
        _preview(cfg, db, rows, file_ids=["fid_one"])


def test_destination_inventory_file_is_selectable(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    db.save_track(
        Track(
            "fid_dest",
            "Artist - Moved.flac",
            is_live_source=False,
            configured_source_id="",
            parent_id=cfg.vault_folder_id,
            observed_parent_id=cfg.vault_folder_id,
            metadata=TrackMetadata(version="v1", artist="Artist", title="Moved", duration=200.0),
        )
    )
    db.update_research_result(
        "fid_dest",
        "success",
        "v1",
        candidates=[
            Candidate(
                "MusicBrainz",
                "Moved",
                ["Artist"],
                duration=200.0,
                genre=["Hardstyle"],
                verification="Duration supported",
                source_family="musicbrainz",
            )
        ],
        provider_calls={"_meta": {"lookup_complete": True}},
    )
    preview = _preview(cfg, db, [_row("fid_dest", "Artist - Moved.flac")], file_ids=["fid_dest"])
    assert preview["selection"]["matched_file_ids"] == ["fid_dest"]
    assert preview["selection"]["planned_file_ids"] == ["fid_dest"]


def test_execution_refuses_rows_outside_the_approved_selection_even_with_a_valid_digest(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _seed_track(db, "fid_one")
    _seed_track(db, "fid_two")
    rows = [_row("fid_one"), _row("fid_two")]
    wide = _preview(cfg, db, rows, max_row_updates=25)

    # Simulate a planner/JSON edit that declares a one-file scope but carries two rows, with a
    # digest recomputed over that tampered payload: the execution scope check must still refuse it.
    wide["selected_file_ids"] = ["fid_one"]
    wide["preview_sha256"] = _compute_preview_sha256(
        cfg.sheet_id,
        wide["proposed_row_updates"],
        wide.get("header_writes") or [],
        scope=_preview_scope(wide),
    )
    sheet = FakeTracksSheet(rows)
    with pytest.raises(RuntimeError, match="outside its approved --file-id scope"):
        execute_approved_tracks_writes(cfg, db, sheet, wide, wide["preview_sha256"])
    assert sheet.write_calls == 0


def test_digest_tampering_is_rejected(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _seed_track(db, "fid_one")
    preview = _preview(cfg, db, [_row("fid_one")])
    preview["proposed_row_updates"][0]["cell_writes"][0]["after"] = "TAMPERED"
    sheet = FakeTracksSheet([_row("fid_one")])
    with pytest.raises(RuntimeError, match="integrity SHA-256"):
        execute_approved_tracks_writes(cfg, db, sheet, preview, preview["preview_sha256"])
    assert sheet.write_calls == 0


# --------------------------------------------------------------------------------------------
# Stage 2: taxonomy pair consistency
# --------------------------------------------------------------------------------------------

def _lock_row(genre, subgenre):
    row = [""] * 27
    row[2] = genre
    row[3] = subgenre
    return row


def test_taxonomy_pair_validator_uses_the_configured_mapping():
    assert validate_effective_pair("Hardstyle", "Rawstyle") == (True, "")
    assert validate_effective_pair("Hardstyle", "Needs Review") == (True, "")
    ok, reason = validate_effective_pair("Hardcore", "Rawstyle")
    assert not ok and "subgenre_parent_mismatch" in reason
    ok, reason = validate_effective_pair("Hardstyle", "Made Up Style")
    assert not ok and reason.startswith("unknown_subgenre")
    ok, reason = validate_effective_pair("", "Rawstyle")
    assert not ok and reason.startswith("unknown_parent_genre")


def test_incompatible_changed_pair_holds_both_fields_and_preserves_flags():
    row = _lock_row("Unclassified", "Needs Review")
    out, decisions, changes = planned_row(
        [],
        {"genre": "Hardcore", "subgenre": "Rawstyle"},
        row,
        overrides={"genre": "Hardcore", "subgenre": "Rawstyle"},
    )
    assert changes == []
    assert out[2] == "Unclassified" and out[3] == "Needs Review"
    assert decisions["genre"] == "PAIR_INCOMPATIBLE_HOLD"
    assert decisions["subgenre"] == "PAIR_INCOMPATIBLE_HOLD"
    assert "pair is incompatible" in out[17]


def test_compatible_pair_can_still_be_proposed():
    row = _lock_row("Unclassified", "Needs Review")
    out, decisions, changes = planned_row(
        [],
        {"genre": "Hardstyle", "subgenre": "Rawstyle"},
        row,
        overrides={"genre": "Hardstyle", "subgenre": "Rawstyle"},
    )
    assert set(changes) == {"genre", "subgenre"}
    assert out[2] == "Hardstyle" and out[3] == "Rawstyle"
    assert decisions["genre"] in ("HIGH_LOCKED", "MEDIUM_PROVISIONAL")
    assert decisions["subgenre"] in ("HIGH_LOCKED", "MEDIUM_PROVISIONAL")


def test_umbrella_upgrade_is_held_when_existing_subgenre_is_unmapped():
    # A+ Superstar 2k21 regression: Dance & Club -> Hardstyle would leave "Hands Up - Dancecore".
    row = _lock_row("Dance & Club", "Hands Up - Dancecore")
    out, decisions, changes = planned_row([], {"genre": "Hardstyle"}, row, overrides={"genre": "Hardstyle"})
    assert changes == []
    assert out[2] == "Dance & Club"
    assert decisions["genre"] == "PAIR_INCOMPATIBLE_HOLD"


def test_subgenre_only_change_is_held_when_it_conflicts_with_existing_parent():
    # Audien - Learn To Love Again regression: House + proposed Dance Pop.
    row = _lock_row("House", "Needs Review")
    out, decisions, changes = planned_row([], {"subgenre": "Dance Pop"}, row, overrides={"subgenre": "Dance Pop"})
    assert changes == []
    assert out[3] == "Needs Review"
    assert decisions["subgenre"] == "PAIR_INCOMPATIBLE_HOLD"


# --------------------------------------------------------------------------------------------
# Stage 3: post-move membership and recovery
# --------------------------------------------------------------------------------------------

def _membership_db(tmp_path, source_ids, destination_ids):
    cfg = _cfg(tmp_path)
    db = Database(cfg.db_path)
    for fid in source_ids:
        db.save_track(
            Track(
                fid,
                f"{fid}.flac",
                is_live_source=True,
                configured_source_id=cfg.source_folder_id,
                parent_id=cfg.source_folder_id,
                observed_parent_id=cfg.source_folder_id,
                metadata=TrackMetadata(version="v1", artist="Artist", title=fid, duration=200.0),
            )
        )
    for fid in destination_ids:
        db.save_track(
            Track(
                fid,
                f"{fid}.flac",
                is_live_source=False,
                configured_source_id="",
                parent_id=cfg.vault_folder_id,
                observed_parent_id=cfg.vault_folder_id,
                metadata=TrackMetadata(version="v1", artist="Artist", title=fid, duration=200.0),
            )
        )
    with db._get_connection() as conn:
        for fid in source_ids:
            conn.execute(
                "INSERT OR REPLACE INTO root_membership VALUES ('source', ?, ?, ?, ?, 0, 0)",
                (cfg.source_folder_id, fid, cfg.source_folder_id, json.dumps([f"{fid}.flac"])),
            )
        for fid in destination_ids:
            conn.execute(
                "INSERT OR REPLACE INTO root_membership VALUES ('destination', ?, ?, ?, ?, 0, 0)",
                (cfg.vault_folder_id, fid, cfg.vault_folder_id, json.dumps([f"{fid}.flac"])),
            )
    return cfg, db


def _add_evidence(db, fids):
    for fid in fids:
        db.update_research_result(
            fid,
            "success",
            "v1",
            candidates=[
                Candidate("MusicBrainz", fid, ["Artist"], duration=200.0, genre=["Hardstyle"],
                          verification="Duration supported", source_family="musicbrainz"),
                Candidate("Discogs release", fid, ["Artist"], duration=200.0, genre=["Hardstyle"],
                          verification="Duration supported", source_family="discogs"),
            ],
            provider_calls={"_meta": {"lookup_complete": True}},
        )


def _drive_for(cfg, source_ids):
    return FakeDrive(
        cfg,
        [{"id": fid, "name": f"{fid}.flac", "parents": [cfg.source_folder_id]} for fid in source_ids],
    )


def test_verified_move_updates_membership_and_preserves_evidence(tmp_path):
    source_ids = [f"s{i}" for i in range(8)]
    destination_ids = [f"d{i}" for i in range(4)]
    cfg, db = _membership_db(tmp_path, source_ids, destination_ids)
    _add_evidence(db, ["s0", "s1", "s2"])
    drive = _drive_for(cfg, source_ids)

    before = db.get_inventory_summary()
    assert (before["source_membership_tracks"], before["destination_tracks"], before["unique_library_tracks"]) == (8, 4, 12)

    plan = build_move_plan(
        db, cfg, drive,
        source_folder_id=cfg.source_folder_id,
        vault_folder_id=cfg.vault_folder_id,
        max_items=3,
    )
    moved_ids = [item["file_id"] for item in plan["items"]]
    assert set(moved_ids) == {"s0", "s1", "s2"}
    result = execute_move_plan(cfg, db, drive, plan, plan["plan_sha256"], max_items=3)
    assert result["counts"]["moved"] == 3

    after = db.get_inventory_summary()
    assert (after["source_membership_tracks"], after["destination_tracks"], after["unique_library_tracks"]) == (5, 7, 12)
    assert after["overlapping_root_tracks"] == 0

    track = db.get_track("s0")
    assert track.metadata.artist == "Artist"
    assert track.research_status == "success"
    assert len(db.get_candidates("s0")) == 2

    journal = db.get_rollback_manifest(result["manifest_id"])
    for fid in moved_ids:
        assert journal["items"][fid]["local_membership"] == "updated"


def test_local_commit_failure_is_durable_and_repaired_without_removing_again(tmp_path, monkeypatch):
    cfg, db = _membership_db(tmp_path, ["s0"], [])
    _add_evidence(db, ["s0"])
    drive = _drive_for(cfg, ["s0"])
    plan = build_move_plan(db, cfg, drive, source_folder_id=cfg.source_folder_id,
                           vault_folder_id=cfg.vault_folder_id, max_items=1)
    original = db.mark_track_moved

    def _fail(*args, **kwargs):
        raise RuntimeError("simulated local database failure")

    monkeypatch.setattr(db, "mark_track_moved", _fail)
    result = execute_move_plan(cfg, db, drive, plan, plan["plan_sha256"], max_items=1)
    journal = db.get_rollback_manifest(result["manifest_id"])
    record = journal["items"]["s0"]
    assert record["state"] == "moved"
    assert record["local_membership"] == "failed"
    moves_before = len(drive.move_calls)
    stats = db.get_inventory_summary()
    assert stats["source_membership_tracks"] == 1 and stats["destination_tracks"] == 0

    monkeypatch.setattr(db, "mark_track_moved", original)
    report = repair_local_membership(cfg, db, drive, result["manifest_id"], apply=True)
    assert report["counts"]["updated"] == 1
    assert len(drive.move_calls) == moves_before  # repair never re-issues a move

    stats = db.get_inventory_summary()
    assert (stats["source_membership_tracks"], stats["destination_tracks"], stats["unique_library_tracks"]) == (0, 1, 1)


def test_verified_rollback_reconciles_membership_in_the_opposite_direction(tmp_path):
    cfg, db = _membership_db(tmp_path, ["s0"], [])
    _add_evidence(db, ["s0"])
    drive = _drive_for(cfg, ["s0"])
    plan = build_move_plan(db, cfg, drive, source_folder_id=cfg.source_folder_id,
                           vault_folder_id=cfg.vault_folder_id, max_items=1)
    result = execute_move_plan(cfg, db, drive, plan, plan["plan_sha256"], max_items=1)
    assert db.get_inventory_summary()["destination_tracks"] == 1

    rollback = build_rollback_plan(db, result["manifest_id"])
    assert rollback["items"]
    rb = rollback_move_plan(cfg, db, drive, rollback, rollback["plan_sha256"])
    assert rb["counts"]["restored"] == 1

    stats = db.get_inventory_summary()
    assert (stats["source_membership_tracks"], stats["destination_tracks"], stats["unique_library_tracks"]) == (1, 0, 1)
    track = db.get_track("s0")
    assert track.is_live_source is True
    assert track.parent_id == cfg.source_folder_id


def test_legacy_journal_without_membership_fields_repairs_safely(tmp_path):
    cfg, db = _membership_db(tmp_path, ["s0"], [])
    drive = _drive_for(cfg, ["s0"])
    # Legacy v2.0.7 journal shape: no local_membership fields at all.
    db.save_rollback_manifest(
        "drive_move_0e566c8fabc4",
        "applied",
        {
            "kind": "drive_move_execution",
            "status": "applied",
            "items": {
                "s0": {
                    "file_id": "s0",
                    "name": "s0.flac",
                    "state": "moved",
                    "source_parent_id": cfg.source_folder_id,
                    "destination_parent_id": "VAULT_HS",
                }
            },
        },
    )
    drive.items["s0"]["parents"] = ["VAULT_HS"]
    dry = repair_local_membership(cfg, db, drive, "drive_move_0e566c8fabc4")
    assert dry["read_only"] is True and dry["counts"]["would_update"] == 1
    assert db.get_inventory_summary()["destination_tracks"] == 0

    applied = repair_local_membership(cfg, db, drive, "drive_move_0e566c8fabc4", apply=True)
    assert applied["counts"]["updated"] == 1
    assert db.get_inventory_summary()["destination_tracks"] == 1
    assert drive.move_calls == []


# --------------------------------------------------------------------------------------------
# Stage 4: catalogue-only gate
# --------------------------------------------------------------------------------------------

def test_catalogue_only_excludes_acoustic_evidence_and_reports_gates(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    acoustic = Candidate(
        "Local Acoustic DSP",
        "Title",
        ["Artist"],
        bpm=150.0,
        key="8A",
        verification="Duration supported",
        source_family="local_acoustic",
        match_confidence="MEDIUM",
        source_metadata={"analyzer_version": ACOUSTIC_ANALYZER_VERSION, "bpm_confidence": "HIGH", "key_confidence": "HIGH"},
    )
    _seed_track(db, "fid_cat", genre=("Rawstyle",), existing_candidates=[
        Candidate("MusicBrainz", "Title", ["Artist"], duration=200.0, genre=["Rawstyle"],
                  verification="Duration supported", source_family="musicbrainz"),
        acoustic,
    ])
    rows = [_row("fid_cat", genre="Hardstyle", subgenre="Needs Review")]
    preview = _preview(
        cfg, db, rows,
        file_ids=["fid_cat"],
        writable_fields=["genre", "subgenre"],
        catalogue_only=True,
    )

    assert preview["catalogue_only"] is True
    assert preview["selection"]["planned_file_ids"] == ["fid_cat"]
    assert preview["summary"]["catalogue_acoustic_candidates_excluded"] >= 1
    fields = {fc["field"] for item in preview["proposed_row_updates"] for fc in item["field_changes"]}
    assert fields == {"subgenre"}
    assert all("local_acoustic" not in fc["provenance"] for item in preview["proposed_row_updates"] for fc in item["field_changes"])
    assert preview["pilot_gates"]["acoustic_validation"]["status"] == "NO-GO"
    assert preview["pilot_gates"]["catalogue_only"]["status"] == "GO"


def test_catalogue_only_execution_rejects_acoustic_provenance(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _seed_track(db, "fid_cat", genre=("Rawstyle",))
    rows = [_row("fid_cat", genre="Hardstyle", subgenre="Needs Review")]
    preview = _preview(cfg, db, rows, file_ids=["fid_cat"], writable_fields=["genre", "subgenre"], catalogue_only=True)
    assert preview["proposed_row_updates"]

    preview["proposed_row_updates"][0]["field_changes"][0]["provenance"] = ["local_acoustic"]
    preview["preview_sha256"] = _compute_preview_sha256(
        cfg.sheet_id,
        preview["proposed_row_updates"],
        preview.get("header_writes") or [],
        scope=_preview_scope(preview),
    )
    sheet = FakeTracksSheet(rows)
    with pytest.raises(RuntimeError, match="acoustic-derived"):
        execute_approved_tracks_writes(cfg, db, sheet, preview, preview["preview_sha256"])
    assert sheet.write_calls == 0


# --------------------------------------------------------------------------------------------
# Stage 5: read-only diagnostics
# --------------------------------------------------------------------------------------------

def test_id_set_reconciliation_reports_both_directions_without_writes(tmp_path):
    cfg = _cfg(tmp_path)
    db = Database(cfg.db_path)
    memberships = (
        ("s1", "source", cfg.source_folder_id),
        ("s2", "source", cfg.source_folder_id),
        ("d1", "destination", cfg.vault_folder_id),
    )
    for fid, _role, _root in memberships:
        db.save_track(Track(fid, f"{fid}.flac"))
    with db._get_connection() as conn:
        for fid, role, root in memberships:
            conn.execute(
                "INSERT OR REPLACE INTO root_membership VALUES (?, ?, ?, ?, ?, 0, 0)",
                (role, root, fid, root, json.dumps([f"{fid}.flac"])),
            )

    rows = [_row("s1"), _row("s1", "Duplicate.flac"), _row("", "No ID.flac"), _row("sheet_only")]
    report = reconcile_id_sets(db, _index(rows), cfg)

    assert report["read_only"] is True and report["mutations_performed"] is False
    totals = report["totals"]
    assert totals["local_inventory_ids"] == 3
    # A duplicated Drive ID is ambiguous and therefore not indexed as unique, so its local file is
    # reported as missing-from-Sheets rather than guessed at.
    assert totals["missing_from_sheets"] == 3
    assert totals["sheets_only"] == 1
    assert totals["sheet_duplicate_rows"] == 2
    assert totals["sheet_rows_without_id"] == 1
    assert report["missing_from_sheets_by_scope"] == {"source": 2, "destination": 1, "both": 0, "neither": 0}


def test_reconcile_marks_already_correct_only_from_explicit_by_id_expectations(tmp_path):
    cfg = _cfg(tmp_path)
    db = Database(cfg.db_path)
    db.save_rollback_manifest(
        "drive_move_pilot",
        "applied",
        {
            "kind": "drive_move_execution",
            "status": "applied",
            "items": {"fid_one": {"name": "One.flac", "state": "moved", "destination_parent_id": "VD"}},
        },
    )
    rows = [_row("fid_one", genre="Hardstyle", subgenre="Rawstyle")]

    good = reconcile_pilot(
        db,
        drive_journal_id="drive_move_pilot",
        expectations={"fid_one": {"genre": "Hardstyle", "subgenre": "Rawstyle"}},
        sheet_index=_index(rows),
    )
    assert good["rows"][0]["sheets_state"] == "already_correct_verified"
    assert good["rows"][0]["organised"] is True
    assert good["totals"]["next_actions"]["none"] == 1

    bad = reconcile_pilot(
        db,
        drive_journal_id="drive_move_pilot",
        expectations={"fid_one": {"genre": "Techno"}},
        sheet_index=_index(rows),
    )
    assert bad["rows"][0]["sheets_state"] == "expectation_mismatch"
    assert bad["rows"][0]["organised"] is False


def test_cli_exposes_the_new_scoped_pilot_flags():
    parser = build_parser()
    args = parser.parse_args(
        ["sheets-sync", "--file-id", "A", "--file-id", "B", "--fields", "genre,subgenre", "--catalogue-only"]
    )
    assert args.file_id == ["A", "B"]
    assert args.fields == "genre,subgenre"
    assert args.catalogue_only is True
    repair = parser.parse_args(["move-repair-membership", "--manifest", "drive_move_x"])
    assert repair.apply is False
    assert parser.parse_args(["reconcile-id-sets"]).sample_limit == 50
    assert parser.parse_args(["reconcile-pilot"]).expectations == ""
