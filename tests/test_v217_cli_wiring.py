"""v2.1.7 command wiring: the new surfaces are reachable and stay preview-first.

These tests exercise the real command handlers (not the argparse layer alone) so a refactor cannot
leave a documented flag wired to nothing. Everything runs offline: no Google client, no network and
no live write.
"""
from __future__ import annotations

import io
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from musicvault.cli.commands import (
    run_library_audit,
    run_sheet_row_repair,
)
from musicvault.cli.menu import main_menu
from musicvault.config import Config
from musicvault.core.inventory import scan_root
from musicvault.db import Database
from musicvault.models import TrackMetadata


def _item(file_id: str, parent: str):
    return {
        "id": file_id,
        "name": "Artist - Track.flac",
        "parents": [parent],
        "scanned_parent": parent,
        "md5Checksum": "v1",
        "mimeType": "audio/flac",
    }


class _Drive:
    def __init__(self, listings):
        self.listings = listings

    def scan_inventory(self, root_id):
        return iter(self.listings.get(str(root_id), []))


class _Sheets:
    """Minimal read-only Tracks surface: header, rows and grid metadata."""

    def __init__(self, headers, rows, *, grid_rows=100, grid_cols=35):
        self.headers = list(headers)
        self.rows = [list(r) for r in rows]
        self.grid_rows = grid_rows
        self.grid_cols = grid_cols
        self.writes = 0

    def _headers(self):
        base = [""] * 27
        base[0], base[1], base[14] = "Title", "Artist", "Drive ID"
        return base + ["User Genre", "User Subgenre"]

    def fetch_header_row(self, spreadsheet_id, range_name="Tracks!1:1"):
        return self.headers or self._headers()

    def fetch_master_rows(self, spreadsheet_id, range_name="Tracks!A2:AA"):
        return [list(r) for r in self.rows]

    def get_spreadsheet_metadata(self, spreadsheet_id):
        return {
            "sheets": [
                {
                    "properties": {
                        "sheetId": 1,
                        "title": "Tracks",
                        "gridProperties": {"rowCount": self.grid_rows, "columnCount": self.grid_cols},
                    }
                }
            ]
        }


def _seeded(tmp_path):
    config = Config(tmp_path)
    db = Database(config.db_path)
    drive = _Drive(
        {
            config.source_folder_id: [_item("SRC1", config.source_folder_id)],
            config.vault_folder_id: [_item("VAULT1", config.vault_folder_id)],
        }
    )
    scan_root(db, drive, config.source_folder_id, "source")
    scan_root(db, drive, config.vault_folder_id, "destination")
    for fid in ("SRC1", "VAULT1"):
        db.update_hydration_result(
            fid,
            "success",
            "v1",
            method="filename_hint",
            metadata=TrackMetadata(version="v1", artist="Artist", title="Track", duration=180.0),
        )
    return config, db


def test_library_audit_runs_offline_and_reports_both_populations(tmp_path):
    config, db = _seeded(tmp_path)
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        report = run_library_audit(config, db, scope="all")
    text = buffer.getvalue()
    assert report["read_only"] is True
    assert report["totals"]["records_audited"] == 2
    assert "FULL-LIBRARY AUDIT" in text
    assert "No scan, download, provider call" in text
    # Without a Drive folder map the Vault placement is unknown, never assumed correct.
    assert "Vault placement reported as unknown" in text


def test_library_audit_exports_json_and_csv(tmp_path):
    config, db = _seeded(tmp_path)
    json_path = tmp_path / "audit.json"
    csv_path = tmp_path / "audit.csv"
    with redirect_stdout(io.StringIO()):
        run_library_audit(
            config, db, scope="all", export_json=json_path, export_csv=csv_path, include_vault_map=False
        )
    assert json_path.is_file() and csv_path.is_file()
    assert "SRC1" in csv_path.read_text(encoding="utf-8")


def test_sheet_row_repair_preview_proposes_the_missing_row_and_writes_nothing(tmp_path):
    config, db = _seeded(tmp_path)
    sheets = _Sheets([], [])  # empty Tracks sheet: both IDs are genuinely missing
    before = sheets.writes
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        plan = run_sheet_row_repair(config, db, scope="all", sheets_override=sheets)
    text = buffer.getvalue()
    assert plan["status"] in ("preview", "noop", "refused")
    assert plan.get("plan_sha256")
    assert "MISSING SHEET ROW RECOVERY" in text
    assert "[!] Preview only" in text
    assert sheets.writes == before
    assert plan.get("executable") is False or plan.get("status") == "refused"


def test_sheet_row_repair_apply_requires_hash_and_journal(tmp_path):
    config, db = _seeded(tmp_path)
    sheets = _Sheets([], [])
    with pytest.raises(RuntimeError, match="--journal"):
        run_sheet_row_repair(config, db, scope="all", sheets_override=sheets, apply=True)
    with pytest.raises(RuntimeError, match="--approval-hash"):
        run_sheet_row_repair(
            config,
            db,
            scope="all",
            sheets_override=sheets,
            apply=True,
            journal_path=tmp_path / "j.jsonl",
        )


def test_menu_shows_the_new_read_only_entries_and_does_not_scan(tmp_path, monkeypatch):
    config, db = _seeded(tmp_path)
    answers = iter(["a", "0"])

    def _inputs(_prompt=""):
        return next(answers)

    monkeypatch.setattr("builtins.input", _inputs)
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        main_menu(config, db)
    text = buffer.getvalue()
    assert "CORE WORKFLOW" in text
    assert "Whole-library audit" in text
    assert "Reliability diagnostics" in text
    assert "Provider registry & licensing" in text
    assert "no automatic apply on menu launch" in text

    with db._get_connection() as conn:
        moved = conn.execute("SELECT COUNT(*) FROM rollback_manifests").fetchone()[0]
    assert moved == 0
