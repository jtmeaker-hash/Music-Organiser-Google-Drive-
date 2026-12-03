"""
Read-only preflight and pilot reconciliation tests (v2.0.7 safety patch).

* the preflight reports the distinct file IDs it counted and every apply marker / move journal by
  state, and says ``not_checked`` where it could not look, rather than
  inventing zeros;
* it never writes to the database, Sheets or Drive;
* marker/journals durability is visible, including an isolated pilot database comparison;
* reconciliation marks a file fully organised only when both remote outcomes are verified, and never
  retries or compensates.

Sheets and Drive are faked in memory; no network call is made.
"""
import sqlite3

from musicvault.__main__ import build_parser, main
from musicvault.core.pilot_reconcile import reconcile_pilot
from musicvault.core.preflight import build_pilot_preflight
from musicvault.core.sheets_sync import (
    APPLY_STATE_ROLLED_BACK,
    apply_marker_id,
    execute_approved_tracks_writes,
    rollback_sheets_manifest,
)
from tests.test_v207_apply_lifecycle import LifecycleSheet
from tests.test_v207_drive_moves import _setup as drive_setup
from tests.test_v207_sheets_pilot import HEADERS, _preview, _seed_eligible_tracks, _setup, _sheet_rows


class ReadOnlySheets:
    """The read-only surface the preflight uses; it cannot write."""

    def __init__(self, rows):
        self.rows = rows
        self.writes = 0

    def fetch_header_row(self, spreadsheet_id, range_name="Tracks!1:1"):
        return list(HEADERS)

    def fetch_master_rows(self, spreadsheet_id, range_name="Tracks!A2:AA"):
        return [list(r) for r in self.rows]


def _apply(cfg, db, sheet, preview):
    return execute_approved_tracks_writes(cfg, db, sheet, preview, preview["preview_sha256"])


def _drive_journal(db, entries):
    """Store a Drive move journal with deterministic per-file outcomes."""
    items = {}
    for index, (_row_num, fid, name) in enumerate(entries):
        if index == 0:
            items[fid] = {
                "file_id": fid,
                "name": name,
                "state": "moved",
                "detail": "verified by readback",
                "destination_parent_id": "DEST",
                "original_parents": ["SOURCE"],
            }
        elif index == 1:
            items[fid] = {
                "file_id": fid,
                "name": name,
                "state": "failed",
                "detail": "permission denied",
                "destination_parent_id": "DEST",
                "original_parents": ["SOURCE"],
            }
        else:
            items[fid] = {
                "file_id": fid,
                "name": name,
                "state": "already_correct",
                "detail": "file is already at the destination",
                "destination_parent_id": "DEST",
                "original_parents": ["DEST"],
            }
    db.save_rollback_manifest(
        "drive_move_test",
        "partial",
        {
            "kind": "drive_move_execution",
            "mode": "drive_move_plan",
            "plan_sha256": "a" * 64,
            "status": "partial",
            "items": items,
            "created_utc": "2026-01-01T00:00:00+00:00",
        },
    )


# --- Preflight ----------------------------------------------------------------------------------


def test_preflight_is_read_only_and_distinguishes_not_checked_from_zero(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    _seed_eligible_tracks(db, 2)
    markers_before = len(db.list_rollback_manifests())

    payload = build_pilot_preflight(cfg, db)

    assert payload["read_only"] is True
    assert payload["mutations_performed"] is False
    assert payload["inventory"]["status"] == "checked"
    assert payload["inventory"]["live_source_tracks"] == 2
    assert payload["inventory"]["total_records"] == 2

    # Remote sections were not inspected, so they must not report "0 eligible".
    assert payload["sheets_pilot"]["status"] == "not_checked"
    assert "eligible_row_updates" not in payload["sheets_pilot"]
    assert payload["drive_pilot"]["status"] == "not_checked"
    assert "counts" not in payload["drive_pilot"]
    assert "sheets_pilot" in payload["verdict"]["not_checked"]

    assert payload["live_write_gate"]["preflight_performed_writes"] is False
    assert payload["verdict"]["live_writes_enabled"] is False
    assert payload["verdict"]["read_only_planning_ready"] is True
    assert len(db.list_rollback_manifests()) == markers_before


def test_preflight_reports_marker_lifecycle_and_pilot_caps(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed_eligible_tracks(db, 1)
    preview, _rows = _preview(cfg, db, entries)
    sheet = LifecycleSheet(_sheet_rows(entries))
    applied = _apply(cfg, db, sheet, preview)

    payload = build_pilot_preflight(cfg, db)

    markers = payload["durability"]["markers_and_journals"]
    assert markers["status"] == "checked"
    assert markers["sheets_apply_markers"]["by_state"] == {"applied": 1}
    sample = markers["sheets_apply_markers"]["sample"][0]
    assert sample["marker_id"] == apply_marker_id(preview["preview_sha256"])
    assert sample["approval_id"] == preview["approval_id"]
    assert sample["verification_status"] == "verified"
    assert sample["manifest_id"] == applied["manifest_id"]
    assert payload["live_write_gate"]["pilot_caps"] == {
        "sheets_max_rows_per_apply": 25,
        "drive_max_items_per_plan": 10,
    }
    assert payload["environment"]["database_integrity"]["ok"] is True


def test_preflight_remote_checks_plan_without_side_effects(tmp_path):
    config, db, drive = drive_setup(tmp_path, ["f_good", "f_second"])
    config.set("SHEET_ID", "sheet_preflight_1")
    rows = _sheet_rows([(2, "f_good", "Artist - Title 0.flac"), (3, "f_second", "Artist - Title 1.flac")])
    sheets = ReadOnlySheets(rows)

    payload = build_pilot_preflight(config, db, drive=drive, sheets=sheets)

    assert payload["sheets_pilot"]["status"] == "checked"
    assert payload["sheets_pilot"]["writes_performed"] is False
    assert payload["sheets_pilot"]["eligible_row_updates"] >= 1
    assert payload["drive_pilot"]["status"] == "checked"
    assert payload["drive_pilot"]["moves_performed"] is False
    assert payload["drive_pilot"]["counts"]["executable_items"] == 2
    assert drive.move_calls == []
    assert len(db.list_rollback_manifests()) == 0


def test_preflight_compares_an_isolated_pilot_database(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    _seed_eligible_tracks(db, 1)

    pilot_dir = tmp_path / "pilot"
    pilot_dir.mkdir()
    with sqlite3.connect(str(cfg.db_path)) as source, sqlite3.connect(str(pilot_dir / "musicvault.db")) as target:
        source.backup(target)
    with sqlite3.connect(str(pilot_dir / "musicvault.db")) as conn:
        conn.execute(
            "INSERT INTO rollback_manifests (manifest_id, status, created_utc, manifest_json) "
            "VALUES (?, ?, ?, ?)",
            ("sheets_apply_pilotonly", "applied", "2026-01-01T00:00:00+00:00", '{"kind": "sheets_tracks_apply_marker"}'),
        )
        conn.commit()

    markers_before = len(db.list_rollback_manifests())
    payload = build_pilot_preflight(cfg, db, pilot_dir=pilot_dir)

    check = payload["durability"]["pilot_workspace_check"]
    assert check["status"] == "checked"
    assert check["pilot_markers"] == 1
    assert check["missing_in_current_workspace"] == ["sheets_apply_pilotonly"]
    assert "pilot_markers_missing_from_current_workspace" in payload["verdict"]["warnings"]
    assert len(db.list_rollback_manifests()) == markers_before


def test_preflight_does_not_create_a_missing_database(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "fresh_config"
    monkeypatch.setenv("MUSICVAULT_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("HOME", str(tmp_path))

    assert main(["preflight"]) == 0

    assert not (cfg_dir / "musicvault.db").exists()


def test_preflight_cli_defaults_are_read_only():
    parser = build_parser()
    args = parser.parse_args(["preflight"])
    assert args.remote is False
    assert args.pilot_dir == ""
    assert args.sample_limit == 50
    assert parser.parse_args(["preflight", "--remote"]).remote is True

    rb = parser.parse_args(["sheets-sync", "--rollback-manifest", "sheets_tracks_x", "--accept-manual-edit-overwrite"])
    assert rb.accept_manual_edit_overwrite is True
    assert parser.parse_args(["sheets-sync", "--rollback-manifest", "x"]).accept_manual_edit_overwrite is False

    rc = parser.parse_args(["reconcile-pilot", "--sheets-manifest", "m", "--drive-journal", "j"])
    assert rc.sheets_manifest == "m" and rc.drive_journal == "j"


# --- Reconciliation -----------------------------------------------------------------------------


def test_reconcile_marks_organised_only_when_both_outcomes_are_verified(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed_eligible_tracks(db, 3)
    preview, _rows = _preview(cfg, db, entries)
    sheet = LifecycleSheet(_sheet_rows(entries))
    applied = _apply(cfg, db, sheet, preview)
    _drive_journal(db, entries)

    payload = reconcile_pilot(db, sheets_manifest_id=applied["manifest_id"], drive_journal_id="drive_move_test")

    rows = {row["file_id"]: row for row in payload["rows"]}
    assert payload["totals"]["files"] == 3
    # Two verified outcomes: the moved file and the file already at its destination.
    assert payload["totals"]["organised"] == 2
    assert payload["totals"]["not_organised"] == 1

    assert rows["fid_elig_0"]["organised"] is True
    assert rows["fid_elig_0"]["next_action"] == "none"
    assert rows["fid_elig_0"]["sheets_state"] == "applied_verified"
    assert rows["fid_elig_0"]["drive_state"] == "moved"

    assert rows["fid_elig_1"]["organised"] is False
    assert rows["fid_elig_1"]["next_action"] == "review_drive_failure_and_replan"

    assert rows["fid_elig_2"]["organised"] is True  # already at destination counts as verified
    assert rows["fid_elig_2"]["drive_state"] == "already_correct"

    assert payload["read_only"] is True
    assert payload["mutations_performed"] is False


def test_reconcile_reports_awaiting_side_without_inventing_state(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed_eligible_tracks(db, 2)
    _drive_journal(db, entries)

    drive_only = reconcile_pilot(db, drive_journal_id="drive_move_test")
    assert drive_only["sheets"]["status"] == "not_supplied"
    assert drive_only["totals"]["organised"] == 0
    assert {row["next_action"] for row in drive_only["rows"]} == {"await_sheets_write"}

    preview, _rows = _preview(cfg, db, entries)
    sheet = LifecycleSheet(_sheet_rows(entries))
    applied = _apply(cfg, db, sheet, preview)
    sheets_only = reconcile_pilot(db, sheets_manifest_id=applied["manifest_id"])
    assert sheets_only["drive"]["status"] == "not_supplied"
    assert sheets_only["totals"]["organised"] == 0
    assert {row["next_action"] for row in sheets_only["rows"]} == {"await_drive_move"}


def test_reconcile_reflects_a_verified_rollback(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed_eligible_tracks(db, 1)
    preview, _rows = _preview(cfg, db, entries)
    sheet = LifecycleSheet(_sheet_rows(entries))
    applied = _apply(cfg, db, sheet, preview)
    _drive_journal(db, entries)
    rollback_sheets_manifest(cfg, db, sheet, applied["manifest_id"])

    payload = reconcile_pilot(db, sheets_manifest_id=applied["manifest_id"], drive_journal_id="drive_move_test")

    row = payload["rows"][0]
    assert row["sheets_state"] == APPLY_STATE_ROLLED_BACK
    assert row["organised"] is False
    assert row["next_action"] == "sheets_rolled_back"
    assert payload["sheets"]["verification"]["status"] == "verified"
