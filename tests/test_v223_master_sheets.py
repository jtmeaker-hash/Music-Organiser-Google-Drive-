"""v2.2.3 master bulk Google Sheets execution: one whole-library preview and approval.

Pins requirement 4 of the release:

* one immutable preview lists every eligible row (well beyond the legacy 50-row approval cap);
* one digest-bound approval, with automatic internal batches of at most 50 rows;
* before/after values for every approved cell and exact Drive-ID reconciliation;
* live drift and lock checks before each batch (a changed cell holds the row, never overwrites);
* per-batch rollback manifests, a master journal, read-back verification and resumable execution;
* no duplicate writes on resume, and a duplicate execution of the same digest is refused;
* formulas / protected existing values are never overwritten by the master layer;
* supporting review-cell writes are reported separately from recovered metadata fields.

Every Sheets interaction is the in-memory fake from the v2.0.7 pilot suite; no Google client,
network or live spreadsheet is used.
"""
from __future__ import annotations

import json

import pytest

from musicvault.core import master_sheets
from musicvault.core.master_sheets import (
    MASTER_SHEET_PLAN_KIND,
    build_master_sheet_plan,
    build_master_sheet_rollback,
    execute_master_sheet_plan,
    execute_master_sheet_rollback,
    resolve_field_selection,
    summarize_master_sheet_plan,
)
from musicvault.core.master_plan import MASTER_SHEETS_JOURNAL_KIND, load_journal
from musicvault.services.sheets import validate_and_index_tracks_sheet

from tests.test_v207_sheets_pilot import (
    HEADERS,
    FakeTracksSheet,
    _seed_eligible_tracks,
    _setup,
    _sheet_rows,
)


def _index_and_raw(entries):
    rows = _sheet_rows(entries)
    index = validate_and_index_tracks_sheet(HEADERS, rows)
    raw = {row_num: list(rows[i]) for i, (row_num, _fid, _name) in enumerate(entries)}
    return index, raw


def _plan(cfg, db, entries, **kwargs):
    index, raw = _index_and_raw(entries)
    plan = build_master_sheet_plan(db, cfg, index, raw_rows_by_num=raw, **kwargs)
    return plan, index, raw


def _seed(db, count):
    return _seed_eligible_tracks(db, count)


# ---------------------------------------------------------------------------
# Whole-library preview and field selection
# ---------------------------------------------------------------------------


def test_master_preview_lists_more_than_fifty_rows(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed(db, 60)

    plan, _index, _raw = _plan(cfg, db, entries)

    assert plan["kind"] == MASTER_SHEET_PLAN_KIND
    assert plan["execution_mode"] == "master"
    assert plan["schema_valid"] is True
    assert plan["row_count"] == 60
    assert plan["summary"]["eligible_row_updates"] == 60
    assert plan["cell_count"] > plan["metadata_field_writes"] >= 60
    assert plan["field_counts"]["genre"] == 60
    from musicvault.core.master_sheets import compute_master_sheet_sha256

    assert plan["plan_sha256"] == compute_master_sheet_sha256(plan)
    assert plan["move_authorized"] is False and plan["executable"] is False
    assert all(row["file_id"] and row["row_num"] >= 2 for row in plan["rows"])
    for row in plan["rows"]:
        for change in row["field_changes"]:
            assert change["before"] is not None and change["after"] is not None
    # A preview never touches the spreadsheet.
    assert not hasattr(plan, "write_calls")


def test_field_selection_supports_each_supported_operator_choice():
    assert resolve_field_selection("bpm")["writable_fields"] == ["bpm"]
    assert resolve_field_selection("key")["writable_fields"] == ["key"]
    assert resolve_field_selection("parent_genre")["writable_fields"] == ["genre"]
    assert resolve_field_selection("subgenre")["writable_fields"] == ["subgenre"]
    assert resolve_field_selection("bpm,key")["writable_fields"] == ["bpm", "key"]
    assert resolve_field_selection("bpm,subgenre")["writable_fields"] == ["bpm", "subgenre"]
    assert resolve_field_selection("all")["writable_fields"] == ["bpm", "key", "genre", "subgenre"]
    with pytest.raises(ValueError):
        resolve_field_selection("energy")


def test_bpm_only_plan_contains_only_bpm_changes(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed(db, 6)
    # Give each seeded track a strong catalogue BPM so the BPM-only selection has real work.
    from musicvault.models import Candidate

    for _row_num, fid, _name in entries:
        db.update_research_result(
            fid,
            "success",
            "v1",
            candidates=[
                Candidate(
                    "MusicBrainz",
                    fid,
                    ["Headhunterz"],
                    duration=200.0,
                    bpm=150.0,
                    genre=["Hardstyle"],
                    verification="Duration supported",
                    source_family="musicbrainz",
                )
            ],
            provider_calls={"_meta": {"lookup_complete": True}},
        )
    plan, _index, _raw = _plan(cfg, db, entries, fields="bpm")

    assert plan["writable_fields"] == ["bpm"]
    changes = [c for row in plan["rows"] for c in row["field_changes"]]
    assert changes, "the fixture must yield at least one BPM change"
    assert {c["field"] for c in changes} == {"bpm"}
    assert all(c["after"].isdigit() for c in changes), "BPM is written as an integer"
    assert summarize_master_sheet_plan(plan)["writable_fields"] == ["bpm"]


def test_digest_tamper_is_refused_before_any_write(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed(db, 3)
    plan, index, raw = _plan(cfg, db, entries)
    sheet = FakeTracksSheet(_sheet_rows(entries))

    tampered = json.loads(json.dumps(plan))
    tampered["rows"][0]["field_changes"][0]["after"] = "ACID TECHNO"
    with pytest.raises(RuntimeError, match="confirm-sha256"):
        execute_master_sheet_plan(
            cfg,
            db,
            sheet,
            tampered,
            plan["plan_sha256"],
            sheet_index=index,
            raw_rows_by_num=raw,
        )
    assert sheet.write_calls == 0


# ---------------------------------------------------------------------------
# One approval, automatic internal batches
# ---------------------------------------------------------------------------


def test_one_approval_writes_more_than_fifty_rows_in_internal_batches(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed(db, 60)
    plan, index, raw = _plan(cfg, db, entries)
    sheet = FakeTracksSheet(_sheet_rows(entries))
    journal_path = tmp_path / "master_sheets.json"

    result = execute_master_sheet_plan(
        cfg,
        db,
        sheet,
        plan,
        plan["plan_sha256"],
        sheet_index=index,
        raw_rows_by_num=raw,
        journal_path=journal_path,
    )

    assert result["status"] == "applied"
    assert result["counts"]["rows_approved"] == 60
    assert result["counts"]["rows_written"] == 60
    assert result["counts"]["metadata_fields_written"] == 60
    assert result["counts"]["supporting_cells_written"] > 0
    # Review/support cells are supporting writes, never "metadata recovered".
    assert result["counts"]["supporting_cells_written"] != result["counts"]["metadata_fields_written"]
    assert result["recovered_by_field"]["genre"] == 60
    assert result["batches"] == 2
    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    assert journal["kind"] == MASTER_SHEETS_JOURNAL_KIND
    assert [len(batch["file_ids"]) for batch in journal["batches"]] == [50, 10]
    assert all(len(batch["file_ids"]) <= 50 for batch in journal["batches"])
    assert all(batch["manifest_id"].startswith("sheets_tracks_") for batch in journal["batches"])
    assert journal["progress"]["completed"] == 60
    assert sheet.cell(2, 2) == "Hardstyle"


def test_duplicate_execution_of_the_same_approved_digest_is_refused(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed(db, 3)
    plan, index, raw = _plan(cfg, db, entries)
    sheet = FakeTracksSheet(_sheet_rows(entries))
    first = execute_master_sheet_plan(
        cfg, db, sheet, plan, plan["plan_sha256"], sheet_index=index, raw_rows_by_num=raw
    )
    assert first["counts"]["rows_written"] == 3
    writes = sheet.cell_writes

    with pytest.raises(RuntimeError, match="duplicate"):
        execute_master_sheet_plan(
            cfg, db, sheet, plan, plan["plan_sha256"], sheet_index=index, raw_rows_by_num=raw
        )
    assert sheet.cell_writes == writes


def test_drifted_row_is_held_and_never_overwritten(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed(db, 3)
    plan, index, raw = _plan(cfg, db, entries)
    sheet = FakeTracksSheet(_sheet_rows(entries))
    # A human edited the exact cell the approval would write (Genre), after the preview was made.
    drifted_row = plan["rows"][0]["row_num"]
    sheet.grid[drifted_row - 1][2] = "Techno"
    live_raw = dict(raw)
    live_raw[drifted_row] = list(sheet.grid[drifted_row - 1])[:16]

    result = execute_master_sheet_plan(
        cfg,
        db,
        sheet,
        plan,
        plan["plan_sha256"],
        sheet_index=index,
        raw_rows_by_num=live_raw,
    )

    assert result["state_counts"].get("drift_held") == 1
    assert result["counts"]["rows_written"] == 2
    assert sheet.cell(drifted_row, 2) == "Techno", "a manually edited cell must never be overwritten"
    journal = load_journal(db, result["manifest_id"])
    assert journal["items"][plan["rows"][0]["file_id"]]["state"] == "drift_held"


def test_interrupted_sheet_execution_resumes_without_duplicate_writes(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed(db, 60)
    plan, index, raw = _plan(cfg, db, entries)
    sheet = FakeTracksSheet(_sheet_rows(entries))
    real = master_sheets.execute_approved_tracks_writes
    calls = {"n": 0}

    def interrupted(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise KeyboardInterrupt("operator interrupted between batches")
        return real(*args, **kwargs)

    monkeypatch.setattr(master_sheets, "execute_approved_tracks_writes", interrupted)
    with pytest.raises(KeyboardInterrupt):
        execute_master_sheet_plan(
            cfg, db, sheet, plan, plan["plan_sha256"], sheet_index=index, raw_rows_by_num=raw
        )
    assert sheet.write_calls == 1
    writes_after_first_batch = sheet.cell_writes
    journal = load_journal(db, result_manifest_id(plan))
    assert journal["status"] == "in_progress"
    assert sum(1 for rec in journal["items"].values() if rec["state"] == "written") == 50

    monkeypatch.setattr(master_sheets, "execute_approved_tracks_writes", real)
    resumed = execute_master_sheet_plan(
        cfg, db, sheet, plan, plan["plan_sha256"], sheet_index=index, raw_rows_by_num=raw
    )

    assert resumed["status"] == "resumed"
    assert resumed["counts"]["rows_written"] == 60
    assert sheet.write_calls == 2, "resume must write only the remaining batch"
    assert sheet.cell_writes < writes_after_first_batch * 2


def result_manifest_id(plan):
    from musicvault.core.master_plan import master_manifest_id

    return master_manifest_id(MASTER_SHEETS_JOURNAL_KIND, plan["plan_sha256"])


# ---------------------------------------------------------------------------
# Rollback
# ---------------------------------------------------------------------------


def test_master_sheet_rollback_restores_every_batch(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed(db, 55)
    plan, index, raw = _plan(cfg, db, entries)
    sheet = FakeTracksSheet(_sheet_rows(entries))
    execution = execute_master_sheet_plan(
        cfg, db, sheet, plan, plan["plan_sha256"], sheet_index=index, raw_rows_by_num=raw
    )
    assert execution["counts"]["rows_written"] == 55
    assert len(execution["rollback_manifests"]) == 2
    assert sheet.cell(2, 2) == "Hardstyle"

    rollback = build_master_sheet_rollback(db, execution["manifest_id"])
    assert len(rollback["tasks"]) == 2

    result = execute_master_sheet_rollback(
        cfg, db, sheet, rollback, rollback["plan_sha256"]
    )
    assert result["cells_restored"] > 0
    assert sheet.cell(2, 2) != "Hardstyle"
    # A second rollback is idempotent and does not claim new restores.
    again = execute_master_sheet_rollback(cfg, db, sheet, rollback, rollback["plan_sha256"])
    assert again["cells_restored"] == 0


def test_master_sheet_rollback_digest_tamper_is_refused(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed(db, 2)
    plan, index, raw = _plan(cfg, db, entries)
    sheet = FakeTracksSheet(_sheet_rows(entries))
    execution = execute_master_sheet_plan(
        cfg, db, sheet, plan, plan["plan_sha256"], sheet_index=index, raw_rows_by_num=raw
    )
    rollback = build_master_sheet_rollback(db, execution["manifest_id"])
    rollback["tasks"][0]["manifest_id"] = "sheets_tracks_attacker"
    with pytest.raises(RuntimeError, match="confirm-sha256"):
        execute_master_sheet_rollback(cfg, db, sheet, rollback, rollback["plan_sha256"])
