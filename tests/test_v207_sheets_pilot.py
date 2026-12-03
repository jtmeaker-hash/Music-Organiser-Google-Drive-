"""
v2.0.7 Sheets pilot safety tests (mocked Sheets service only).

Covers the bounded live pilot added on top of the existing approved-preview / SHA-256 workflow:

* at most ``max_row_updates`` rows per approved plan, with the remainder explicitly deferred;
* an approved plan cannot be widened at execution time;
* the same approved preview applies at most once (restart safety);
* written cells are read back and verified, and a mismatch is reported rather than retried;
* acoustic values from an older analyzer are excluded from the write preview.

No real spreadsheet is touched: every Sheets call is served by an in-memory fake.
"""
import re

import pytest

from musicvault.config import Config
from musicvault.core.artist_rules import ensure_default_artist_rules
from musicvault.core.acoustic import ACOUSTIC_ANALYZER_VERSION
from musicvault.core.sheets_sync import (
    build_tracks_write_preview,
    execute_approved_tracks_writes,
)
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata
from musicvault.services.sheets import validate_and_index_tracks_sheet

HEADERS = [
    "Track Name", "Folder", "Genre", "Subgenre", "BPM", "Key", "Artist", "Title",
    "Fmt", "MB", "Link", "Status", "Conf", "Date", "Drive ID", "Notes",
]
COLS = len(HEADERS)


def _a1(rng):
    tab, cell = rng.split("!")
    m = re.match(r"^([A-Z]+)(\d+)(?::([A-Z]+)(\d+))?$", cell)
    assert m, f"unsupported range in test fake: {rng}"
    c1, r1 = m.group(1), int(m.group(2))
    c2, r2 = (m.group(3), int(m.group(4))) if m.group(3) else (c1, r1)
    return tab.strip("'"), _col(c1), r1, _col(c2), r2


def _col(s):
    n = 0
    for ch in s:
        n = n * 26 + (ord(ch) - 64)
    return n - 1


class FakeTracksSheet:
    """Minimal in-memory Tracks tab with optional read-back corruption."""

    def __init__(self, rows, corrupt_readback=False, grid_for_cells=False):
        self.grid = [list(HEADERS) + [""] * 11] + [list(r) + [""] * (27 - COLS) for r in rows]
        self.corrupt_readback = corrupt_readback
        self.grid_for_cells = grid_for_cells
        self.write_calls = 0
        self.cell_writes = 0

    def get_spreadsheet_metadata(self, sid):
        return {"sheets": [{"properties": {"title": "Tracks", "gridProperties": {"rowCount": 200, "columnCount": 27}}}]}

    def ensure_tab_exists(self, sid, tab_name, rows=100, cols=18):
        return None

    def read_values(self, sid, rng):
        tab, c1, r1, c2, r2 = _a1(rng)
        if self.grid_for_cells and c1 == c2 and r1 == r2:
            return [list(row) for row in self.grid]
        out = []
        for row in self.grid[r1 - 1: r2]:
            padded = list(row) + [""] * (c2 + 1 - len(row))
            out.append(padded[c1: c2 + 1])
        return out

    def batch_read_values(self, sid, ranges):
        out = []
        for rng in ranges:
            _tab, c1, r1, c2, r2 = _a1(rng)
            if c1 == c2 and r1 == r2 and self.corrupt_readback:
                out.append([["CORRUPTED"]])
            else:
                out.append(self.read_values(sid, rng))
        return out

    def batch_write_values_raw(self, sid, data):
        self.write_calls += 1
        for entry in data:
            _tab, c1, r1, _c2, _r2 = _a1(entry["range"])
            self.cell_writes += 1
            while len(self.grid) < r1:
                self.grid.append([""] * 27)
            while len(self.grid[r1 - 1]) <= c1:
                self.grid[r1 - 1].append("")
            self.grid[r1 - 1][c1] = entry["values"][0][0]
        return {}

    def cell(self, row_num, col_index):
        return self.grid[row_num - 1][col_index]


def _sheet_rows(entries):
    rows = []
    for row_num, fid, name in entries:
        rows.append([name, "Unsorted", "Unclassified", "Needs Review", "", "", "", "", "FLAC", "20", "", "PENDING", "", "", fid, ""])
    return rows


def _seed_eligible_tracks(db, count):
    entries = []
    for i in range(count):
        fid = f"fid_elig_{i}"
        name = f"Headhunterz - Reignite {i}.flac"
        db.save_track(
            Track(fid, name, is_live_source=True, metadata=TrackMetadata(version="v1", artist="Headhunterz", title=f"Reignite {i}", duration=200.0))
        )
        db.update_research_result(
            fid,
            "success",
            "v1",
            candidates=[
                Candidate(
                    "MusicBrainz",
                    f"Reignite {i}",
                    ["Headhunterz"],
                    duration=200.0,
                    genre=["Hardstyle"],
                    verification="Duration supported",
                    source_family="musicbrainz",
                )
            ],
            provider_calls={"_meta": {"lookup_complete": True}},
        )
        entries.append((i + 2, fid, name))
    return entries


def _preview(cfg, db, entries, max_row_updates=25):
    rows = _sheet_rows(entries)
    index = validate_and_index_tracks_sheet(HEADERS, rows)
    raw = {row_num: rows[i] for i, (row_num, _fid, _name) in enumerate(entries)}
    return build_tracks_write_preview(db, cfg, index, raw_rows_by_num=raw, max_row_updates=max_row_updates), rows


def _setup(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSICVAULT_CONFIG_DIR", str(tmp_path))
    cfg = Config(tmp_path)
    cfg.set("SHEET_ID", "sheet_pilot_1")
    db = Database(cfg.db_path)
    ensure_default_artist_rules(db)
    return cfg, db


def test_preview_caps_rows_and_reports_deferred(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed_eligible_tracks(db, 4)

    preview, _rows = _preview(cfg, db, entries, max_row_updates=2)

    assert preview["max_row_updates"] == 2
    assert preview["summary"]["eligible_row_updates"] == 4
    assert preview["summary"]["planned_row_updates"] == 2
    assert preview["summary"]["rows_deferred_by_limit"] == 2
    assert preview["truncated_by_limit"] is True
    assert len(preview["proposed_row_updates"]) == 2
    assert preview["deferred_row_nums"] == [4, 5]


def test_execute_refuses_a_plan_wider_than_the_limit(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed_eligible_tracks(db, 3)
    preview, rows = _preview(cfg, db, entries, max_row_updates=3)
    sheet = FakeTracksSheet(_sheet_rows(entries))

    with pytest.raises(RuntimeError, match="limit is 1"):
        execute_approved_tracks_writes(cfg, db, sheet, preview, preview["preview_sha256"], max_row_updates=1)
    assert sheet.write_calls == 0


def test_repeat_execution_is_idempotent(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed_eligible_tracks(db, 2)
    preview, _rows = _preview(cfg, db, entries)
    sheet = FakeTracksSheet(_sheet_rows(entries))

    first = execute_approved_tracks_writes(cfg, db, sheet, preview, preview["preview_sha256"])
    assert first["status"] == "applied_verified"
    assert first["rows_updated"] == 2
    assert sheet.cell(2, 2) == "Hardstyle"
    writes_after_first = sheet.cell_writes

    second = execute_approved_tracks_writes(cfg, db, sheet, preview, preview["preview_sha256"])
    assert second["status"] == "already_applied_verified"
    assert second["rows_updated"] == 0
    assert sheet.cell_writes == writes_after_first
    assert second["manifest_id"] == first["manifest_id"]


def test_readback_mismatch_is_reported_not_retried(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed_eligible_tracks(db, 1)
    preview, _rows = _preview(cfg, db, entries)
    sheet = FakeTracksSheet(_sheet_rows(entries), corrupt_readback=True)

    result = execute_approved_tracks_writes(cfg, db, sheet, preview, preview["preview_sha256"])

    assert result["status"] == "applied_verification_mismatch"
    assert result["verification"]["status"] == "mismatch"
    assert result["verification"]["mismatched_count"] >= 1
    assert sheet.write_calls == 1

    again = execute_approved_tracks_writes(cfg, db, sheet, preview, preview["preview_sha256"])
    assert again["status"] == "already_applied_verification_mismatch"
    assert sheet.write_calls == 1


def test_verification_is_unavailable_rather_than_wrong_for_grid_services(tmp_path, monkeypatch):
    """A service that returns a whole grid for a cell range cannot verify; it must not report mismatch."""
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed_eligible_tracks(db, 1)
    preview, _rows = _preview(cfg, db, entries)
    sheet = FakeTracksSheet(_sheet_rows(entries), grid_for_cells=True)

    result = execute_approved_tracks_writes(cfg, db, sheet, preview, preview["preview_sha256"])
    assert result["status"] == "applied"
    assert result["verification"]["status"] == "unavailable"


def _seed_acoustic_track(db, fid, version):
    db.save_track(
        Track(fid, f"{fid}.flac", is_live_source=True, metadata=TrackMetadata(version="v1", artist="Sefa", title="Infinity", duration=210.0))
    )
    db.update_research_result(
        fid,
        "success",
        "v1",
        candidates=[
            Candidate(
                "Local Acoustic DSP",
                "Infinity",
                ["Sefa"],
                bpm=150.0,
                key="8A",
                verification="Duration supported",
                source_family="local_acoustic",
                match_confidence="MEDIUM",
                source_metadata={"analyzer_version": version, "key_confidence": "MEDIUM", "bpm_confidence": "MEDIUM"},
            )
        ],
        provider_calls={"_meta": {"lookup_complete": True}},
    )


def test_stale_acoustic_evidence_is_excluded_from_the_write_preview(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    _seed_acoustic_track(db, "fid_acoustic_old", "2.0.6.4")
    _seed_acoustic_track(db, "fid_acoustic_new", ACOUSTIC_ANALYZER_VERSION)
    entries = [(2, "fid_acoustic_old", "Sefa - Infinity.flac"), (3, "fid_acoustic_new", "Sefa - Infinity (new).flac")]

    rows = _sheet_rows(entries)
    index = validate_and_index_tracks_sheet(HEADERS, rows)
    preview = build_tracks_write_preview(
        db, cfg, index, raw_rows_by_num={2: rows[0], 3: rows[1]}
    )

    assert preview["summary"]["stale_acoustic_candidates_skipped"] == 1
    updated_ids = [item["file_id"] for item in preview["proposed_row_updates"]]
    assert "fid_acoustic_old" not in updated_ids
    changed_fields = {
        item["file_id"]: {c["field"] for c in item["field_changes"]}
        for item in preview["proposed_row_updates"]
    }
    assert changed_fields.get("fid_acoustic_new"), "current acoustic evidence should still be writable"
    assert "key" in changed_fields["fid_acoustic_new"] or "bpm" in changed_fields["fid_acoustic_new"]
