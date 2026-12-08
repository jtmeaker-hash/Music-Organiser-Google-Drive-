"""v2.2.2 consecutive approved Sheet batches advance instead of repeating row 2."""
from __future__ import annotations

from musicvault.core.sheets_sync import build_tracks_write_preview, execute_approved_tracks_writes
from musicvault.services.sheets import validate_and_index_tracks_sheet

from .test_v207_sheets_pilot import (
    FakeTracksSheet,
    HEADERS,
    _preview,
    _seed_eligible_tracks,
    _setup,
    _sheet_rows,
)


def test_second_preview_advances_after_the_first_batch_is_verified(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed_eligible_tracks(db, 4)
    first_preview, _rows = _preview(cfg, db, entries, max_row_updates=2)
    sheet = FakeTracksSheet(_sheet_rows(entries))

    applied = execute_approved_tracks_writes(
        cfg, db, sheet, first_preview, first_preview["preview_sha256"]
    )
    assert applied["status"] == "applied_verified"
    assert applied["rows_updated"] == 2

    # Re-index exactly what the Sheet now holds, as the next preview would.
    current_rows = [list(row[:16]) for row in sheet.grid[1:]]
    index = validate_and_index_tracks_sheet(HEADERS, current_rows)
    raw = {row_num: current_rows[row_num - 2] for row_num, _fid, _name in entries}
    second_preview = build_tracks_write_preview(
        db, cfg, index, raw_rows_by_num=raw, max_row_updates=2
    )

    assert second_preview["summary"]["eligible_row_updates"] == 2
    assert second_preview["summary"]["planned_row_updates"] == 2
    assert second_preview["summary"]["rows_deferred_by_limit"] == 0
    assert second_preview["truncated_by_limit"] is False
    assert second_preview["deferred_row_nums"] == []
    assert second_preview["preview_sha256"] != first_preview["preview_sha256"]
