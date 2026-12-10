"""v2.2.6.1 execution hotfix regressions.

Production failure (v2.2.6, release/v2.2.6 @ 2ebf411): menu option 61 approved the exact pilot
batch ``pilot-b001`` (2 rows, 3 cells) and ``run_sheet_batches`` raised
``NameError: name 'execute_live_field_plan' is not defined`` after the operator had approved it.

These tests drive the real ``run_sheet_batches`` prepare/approve/run path against the real
production executor and a stateful fake Sheets transport. Nothing is monkeypatched into existence
and no lower-level executor call stands in for the entry point.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from musicvault.cli.v225 import run_sheet_batches
from musicvault.core.sheet_batch_queue import (
    approve_queue,
    batch_precondition,
    build_batch_queue,
    classify_batches,
    observations_from_snapshot,
    reconcile_queue,
    verify_approval,
)
from musicvault.core.sheet_live import build_live_field_plan, read_sheet_snapshot

from tests.test_v225_rc2_integration import FakeSheets, _setup, _track

PILOT_IDS = ["FID1", "FID2"]


class WriteThenFail(FakeSheets):
    """A transport that writes the cells and then loses the response (ambiguous outcome)."""

    def batch_write_values_raw(self, spreadsheet_id, data):
        super().batch_write_values_raw(spreadsheet_id, data)
        raise RuntimeError("connection reset after the write")


def _prepare(config, db, sheets, *, ids=None, label="pilot", max_rows=25):
    return run_sheet_batches(
        config,
        db,
        action="prepare",
        selected_file_ids=ids,
        label=label,
        max_rows=max_rows,
        sheets_override=sheets,
    )


def _approve(config, db, queue_path, queue, batch_id):
    return run_sheet_batches(
        config,
        db,
        action="approve",
        queue_path=queue_path,
        confirm_sha256=queue["queue_sha256"],
        batch_id=batch_id,
    )


def _run(config, db, sheets, queue_path, batch_id="", action="run"):
    return run_sheet_batches(
        config,
        db,
        action=action,
        queue_path=queue_path,
        batch_id=batch_id,
        sheets_override=sheets,
        executor_override=sheets,
    )


def _journal(config, db=None):
    """Read durable operation/recovery records (v2.2.7 stores them in SQLite; legacy JSONL is read-only)."""
    from musicvault.core.sheet_batch_queue import JOURNAL_NAME, load_combined_sheet_history
    from musicvault.cli.v225 import _export_root

    path = _export_root(config) / JOURNAL_NAME
    return load_combined_sheet_history(db, path)


def _two_row_library(db):
    _track(db, "FID1", title="Saving Light", bpm=170.0, key="9A", genre="Hardstyle", subgenre="Rawstyle")
    _track(db, "FID2", title="Living Fast", bpm=158.0, key="", genre="Hardstyle", subgenre="Rawstyle")


# ------------------------------------------------------------------------------------------------
# P0: the real entry point executes the approved pilot
# ------------------------------------------------------------------------------------------------

def test_approved_pilot_runs_through_the_real_entry_point(tmp_path):
    """The v2.2.6 NameError cannot recur: the real run path writes and reads back."""
    config, db = _setup(tmp_path)
    _two_row_library(db)
    sheets = FakeSheets()
    sheets.row(2, drive_id="FID1")
    sheets.row(3, drive_id="FID2")

    prepared = _prepare(config, db, sheets, ids=PILOT_IDS)
    queue = prepared["queue"]
    assert queue["status"] == "queued"
    assert queue["counts"]["rows"] == 2
    batch = queue["batches"][0]
    assert batch["batch_id"] == "pilot-b001"
    assert batch["cell_count"] == 7

    _approve(config, db, prepared["queue_path"], queue, batch["batch_id"])
    result = _run(config, db, sheets, prepared["queue_path"], batch["batch_id"])

    assert result["status"] == "executed", result
    assert result["executions"][0]["status"] == "applied_verified"
    assert sheets.get_cell(2, 4) == "170"
    assert sheets.get_cell(2, 5) == "9A"
    assert sheets.get_cell(3, 4) == "158"
    assert result["reconciled"]["counts"]["verified_rows"] == 2
    states = [record["state"] for record in _journal(config, db)]
    assert states == ["started", "verified"]


def test_second_invocation_never_replays_a_verified_batch(tmp_path):
    config, db = _setup(tmp_path)
    _two_row_library(db)
    sheets = FakeSheets()
    sheets.row(2, drive_id="FID1")
    sheets.row(3, drive_id="FID2")
    prepared = _prepare(config, db, sheets, ids=PILOT_IDS)
    queue = prepared["queue"]
    batch_id = queue["batches"][0]["batch_id"]
    _approve(config, db, prepared["queue_path"], queue, batch_id)
    _run(config, db, sheets, prepared["queue_path"], batch_id)
    writes_after_first = len(sheets.writes)

    again = _run(config, db, sheets, prepared["queue_path"], batch_id)
    assert again["status"] == "nothing_to_do"
    assert len(sheets.writes) == writes_after_first
    assert [record["state"] for record in _journal(config, db)].count("verified") == 1


def test_approval_needs_the_exact_digest_and_one_named_batch(tmp_path):
    config, db = _setup(tmp_path)
    _two_row_library(db)
    sheets = FakeSheets()
    sheets.row(2, drive_id="FID1")
    sheets.row(3, drive_id="FID2")
    prepared = _prepare(config, db, sheets, ids=PILOT_IDS)
    queue = prepared["queue"]

    with pytest.raises(RuntimeError, match="exact queue digest"):
        run_sheet_batches(config, db, action="approve", queue_path=prepared["queue_path"])
    with pytest.raises(RuntimeError, match="does not match this queue"):
        run_sheet_batches(
            config,
            db,
            action="approve",
            queue_path=prepared["queue_path"],
            confirm_sha256="not-the-digest",
            batch_id="pilot-b001",
        )
    with pytest.raises(RuntimeError, match="one exact batch"):
        run_sheet_batches(
            config,
            db,
            action="approve",
            queue_path=prepared["queue_path"],
            confirm_sha256=queue["queue_sha256"],
        )


def test_a_changed_approval_file_is_refused(tmp_path):
    config, db = _setup(tmp_path)
    _two_row_library(db)
    sheets = FakeSheets()
    sheets.row(2, drive_id="FID1")
    sheets.row(3, drive_id="FID2")
    prepared = _prepare(config, db, sheets, ids=PILOT_IDS)
    queue = prepared["queue"]
    approved = _approve(config, db, prepared["queue_path"], queue, "pilot-b001")
    path = Path(approved["approval_path"])
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["batches"][0]["row_count"] = 99
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert verify_approval(payload)["valid"] is False
    with pytest.raises(RuntimeError, match="SHA-256"):
        _run(config, db, sheets, prepared["queue_path"], "pilot-b001")
    assert sheets.writes == []


# ------------------------------------------------------------------------------------------------
# P0: resume, preconditions and independent edits
# ------------------------------------------------------------------------------------------------

def test_two_sequential_batches_survive_own_writes_and_a_restart(tmp_path):
    """The v2.2.6 whole-sheet fingerprint made batch 2 stale after batch 1 wrote."""
    config, db = _setup(tmp_path)
    for index in range(30):
        _track(db, f"FID{index:02d}", title=f"Track {index}", bpm=150.0, key="8A")
    sheets = FakeSheets()
    for index in range(30):
        sheets.row(index + 2, drive_id=f"FID{index:02d}")

    prepared = _prepare(config, db, sheets, label="bulk", max_rows=25)
    queue = prepared["queue"]
    assert queue["counts"]["batches"] == 2
    first, second = queue["batches"][0], queue["batches"][1]
    # One approval names one batch. Approve and run batch 1 first.
    _approve(config, db, prepared["queue_path"], queue, first["batch_id"])
    one = _run(config, db, sheets, prepared["queue_path"], first["batch_id"])
    assert one["status"] == "executed"
    # A restart re-reads the journal and re-approves the next batch; batch 1's own writes never make
    # batch 2 stale (the v2.2.6 whole-sheet fingerprint did).
    _approve(config, db, prepared["queue_path"], queue, second["batch_id"])
    two = _run(config, db, sheets, prepared["queue_path"], second["batch_id"], action="resume")
    assert two["status"] == "executed", two
    assert two["executions"][0]["status"] == "applied_verified"
    assert sheets.get_cell(27, 4) == "150"


def test_an_independent_edit_holds_only_the_affected_batch(tmp_path):
    config, db = _setup(tmp_path)
    for index in range(30):
        _track(db, f"FID{index:02d}", title=f"Track {index}", bpm=150.0, key="8A")
    sheets = FakeSheets()
    for index in range(30):
        sheets.row(index + 2, drive_id=f"FID{index:02d}")
    prepared = _prepare(config, db, sheets, label="bulk", max_rows=25)
    queue = prepared["queue"]
    first, second = queue["batches"][0], queue["batches"][1]
    _approve(config, db, prepared["queue_path"], queue, first["batch_id"])

    # An operator edits one target cell of batch 2 before either run.
    sheets.set_cell(27, 4, "999")
    _approve(config, db, prepared["queue_path"], queue, second["batch_id"])
    held = _run(config, db, sheets, prepared["queue_path"], second["batch_id"])
    assert held["status"] == "held"
    assert held["held"][0]["status"] == "changed"
    assert sheets.get_cell(27, 4) == "999"
    assert [record["state"] for record in _journal(config, db)] == []

    # Batch 1 is unaffected by that edit and still runs (re-approved for the restart).
    _approve(config, db, prepared["queue_path"], queue, first["batch_id"])
    ok = _run(config, db, sheets, prepared["queue_path"], first["batch_id"])
    assert ok["status"] == "executed"


# ------------------------------------------------------------------------------------------------
# P0: uncertain outcome and read-only recovery
# ------------------------------------------------------------------------------------------------

def test_uncertain_write_is_recovered_read_only_and_never_replayed(tmp_path):
    config, db = _setup(tmp_path)
    _two_row_library(db)
    sheets = WriteThenFail()
    sheets.row(2, drive_id="FID1")
    sheets.row(3, drive_id="FID2")
    prepared = _prepare(config, db, sheets, ids=PILOT_IDS)
    queue = prepared["queue"]
    batch_id = queue["batches"][0]["batch_id"]
    _approve(config, db, prepared["queue_path"], queue, batch_id)

    failed = _run(config, db, sheets, prepared["queue_path"], batch_id)
    assert failed["status"] == "held"
    assert failed["executions"][0]["status"] == "uncertain"
    assert [record["state"] for record in _journal(config, db)] == ["started", "uncertain"]

    # The cells are at their after values but no verified record proves who wrote them.
    recovery = run_sheet_batches(
        config,
        db,
        action="recover",
        queue_path=prepared["queue_path"],
        batch_id=batch_id,
        sheets_override=sheets,
    )
    assert recovery["status"] == "after_observed_unproven"
    assert recovery["recovery"]["retry_allowed"] is False
    assert recovery["recovery"]["replay_allowed"] is False
    assert recovery["recovery"]["evidence"]["cell_counts"]["expected_after"] == 7
    assert Path(recovery["recovery_path"]).exists()
    # The original durable records are kept; recovery persists one SQLite decision record.
    states = [record["state"] for record in _journal(config, db)]
    assert states[:2] == ["started", "uncertain"]
    assert states[2] == "after_observed_unproven"

    writes_before = len(sheets.writes)
    replay = _run(config, db, sheets, prepared["queue_path"], batch_id, action="resume")
    assert replay["status"] == "held"
    assert len(sheets.writes) == writes_before


def test_recovery_of_an_unwritten_batch_allows_only_a_fresh_approval(tmp_path):
    config, db = _setup(tmp_path)
    _two_row_library(db)
    sheets = FakeSheets()
    sheets.row(2, drive_id="FID1")
    sheets.row(3, drive_id="FID2")
    prepared = _prepare(config, db, sheets, ids=PILOT_IDS)
    queue = prepared["queue"]
    batch_id = queue["batches"][0]["batch_id"]
    _approve(config, db, prepared["queue_path"], queue, batch_id)

    sheets.fail_writes = "Sheets API 500"
    failed = _run(config, db, sheets, prepared["queue_path"], batch_id)
    assert failed["executions"][0]["status"] == "uncertain"
    sheets.fail_writes = None

    recovery = run_sheet_batches(
        config,
        db,
        action="recover",
        queue_path=prepared["queue_path"],
        batch_id=batch_id,
        sheets_override=sheets,
    )
    assert recovery["status"] == "not_written"
    assert recovery["recovery"]["retry_allowed"] is True
    assert recovery["recovery"]["no_prior_write_observed"] is True
    assert recovery["recovery"]["requires_fresh_approval"] is True
    assert sheets.writes == []


# ------------------------------------------------------------------------------------------------
# P0: queue isolation
# ------------------------------------------------------------------------------------------------

def test_reconcile_and_rollback_are_scoped_to_one_queue(tmp_path):
    config, db = _setup(tmp_path)
    _two_row_library(db)
    sheets = FakeSheets()
    sheets.row(2, drive_id="FID1")
    sheets.row(3, drive_id="FID2")

    # Two queues over the same exact file IDs, both planned from the same untouched sheet.
    first = _prepare(config, db, sheets, ids=PILOT_IDS, label="pilot")
    second = _prepare(config, db, sheets, ids=PILOT_IDS, label="bulk")
    queue_a = first["queue"]
    queue_b = second["queue"]
    assert queue_b["queue_sha256"] != queue_a["queue_sha256"]
    batch_a = queue_a["batches"][0]["batch_id"]
    _approve(config, db, first["queue_path"], queue_a, batch_a)
    _run(config, db, sheets, first["queue_path"], batch_a)

    reconciled = run_sheet_batches(
        config, db, action="reconcile", queue_path=second["queue_path"], sheets_override=sheets
    )
    assert reconciled["reconciled"]["counts"]["verified_rows"] == 0
    assert reconciled["reconciled"]["counts"]["queued_rows"] == 2

    rolled = run_sheet_batches(
        config,
        db,
        action="rollback",
        queue_path=second["queue_path"],
        confirm_sha256=queue_b["queue_sha256"],
    )
    assert rolled["status"] == "nothing_to_rollback"
    assert sheets.get_cell(2, 4) == "170"


# ------------------------------------------------------------------------------------------------
# P1: preview provenance
# ------------------------------------------------------------------------------------------------

def test_preview_exposes_before_after_field_confidence_and_provenance(tmp_path):
    config, db = _setup(tmp_path)
    _two_row_library(db)
    sheets = FakeSheets()
    sheets.row(2, drive_id="FID1")
    sheets.row(3, drive_id="FID2")
    prepared = _prepare(config, db, sheets, ids=PILOT_IDS)
    queue = prepared["queue"]
    batch = queue["batches"][0]

    assert batch["preview_cell_count"] == batch["cell_count"] == 7
    assert queue["preview_reconciled"] is True
    changes = [
        (item["file_id"], change) for item in batch["preview"] for change in item["changes"]
    ]
    by_field = {(fid, change["field"]): change for fid, change in changes}
    assert by_field[("FID1", "bpm")]["before"] == ""
    assert by_field[("FID1", "bpm")]["after"] == "170"
    assert by_field[("FID1", "bpm")]["category"] == "fill"
    assert by_field[("FID1", "bpm")]["confidence"] in ("MEDIUM", "HIGH")
    # v2.2.7 (F-02): truthful provenance from the seeded cleared MusicBrainz candidate is preserved.
    assert by_field[("FID1", "bpm")]["evidence_source"] == "musicbrainz"
    assert by_field[("FID1", "bpm")]["missing_provenance"] is False
    assert queue["preview_counts"]["cells"] == 7
    assert queue["preview_counts"]["missing_provenance"] == 0

    reviewed = run_sheet_batches(
        config, db, action="preview", queue_path=prepared["queue_path"], batch_id=batch["batch_id"]
    )
    assert reviewed["batches"][0]["batch_id"] == batch["batch_id"]


# ------------------------------------------------------------------------------------------------
# Preconditions and menu/CLI wiring
# ------------------------------------------------------------------------------------------------

def test_precondition_classifies_each_cell_without_a_whole_sheet_fingerprint(tmp_path):
    config, db = _setup(tmp_path)
    _two_row_library(db)
    sheets = FakeSheets()
    sheets.row(2, drive_id="FID1")
    sheets.row(3, drive_id="FID2")
    prepared = _prepare(config, db, sheets, ids=PILOT_IDS)
    queue = prepared["queue"]
    batch = queue["batches"][0]

    snapshot = read_sheet_snapshot(sheets, config.sheet_id)
    ready = batch_precondition(batch, observations=observations_from_snapshot(snapshot))
    assert ready["status"] == "ready"
    assert ready["counts"]["expected_before"] == 7

    sheets.set_cell(2, 4, "170")
    snapshot = read_sheet_snapshot(sheets, config.sheet_id)
    partial = batch_precondition(batch, observations=observations_from_snapshot(snapshot))
    assert partial["status"] == "partial_after"
    states = {item["batch_id"]: item["state"] for item in classify_batches(queue, [], batch_preconditions={"pilot-b001": partial})}
    assert states["pilot-b001"] == "uncertain"


def test_menu_60_61_62_use_the_real_batch_workflow(tmp_path, monkeypatch):
    import musicvault.cli.menu as menu

    calls = []

    def fake_batches(config, db, **kwargs):
        calls.append(kwargs)
        return {"resume": {"needs_reconcile": []}, "reconciled": {"counts": {}}}

    monkeypatch.setattr(menu, "run_sheet_batches", fake_batches)
    answers = iter(
        [
            "pilot",  # 60 scope
            "FID1,FID2",  # 60 exact IDs
            "all",  # 60 library scope
            "",  # pause
            "1",  # 61 queue number
            "pilot-b001",  # 61 batch id
            "no",  # 61 approval (default NO)
            "",  # pause
            "yes",  # 62 recovery evidence
            "",  # pause
        ]
    )
    monkeypatch.setattr("builtins.input", lambda *_: next(answers))

    from musicvault.cli.v225 import _export_root

    queue_dir = _export_root(menu.Config(tmp_path))
    queue_dir.mkdir(parents=True, exist_ok=True)
    queue_file = queue_dir / "sheet_batch_queue_2.2.6.1_20261209T000000000000Z.json"
    queue_file.write_text(
        json.dumps(
            {
                "queue": {
                    "label": "pilot",
                    "queue_sha256": "digest-a",
                    "counts": {"batches": 1, "rows": 2, "cells": 3},
                    "batches": [
                        {"batch_id": "pilot-b001", "row_count": 2, "cell_count": 3, "digest": "d" * 64}
                    ],
                }
            }
        ),
        encoding="utf-8",
    )

    config = menu.Config(tmp_path)
    config.set("SOURCE_FOLDER_ID", "root_source")
    config.set("VAULT_FOLDER_ID", "root_vault")
    config.set("SHEET_ID", "sheet-rc2-1")
    from musicvault.db import Database

    db = Database(config.db_path)
    menu._sheet_batch_menu(config, db, "60")
    menu._sheet_batch_menu(config, db, "61")
    menu._sheet_batch_menu(config, db, "62")

    actions = [call["action"] for call in calls]
    assert actions[0] == "prepare"
    assert calls[0]["selected_file_ids"] == ["FID1", "FID2"]
    assert calls[0]["label"] == "pilot"
    assert "preview" in actions
    assert "approve" not in actions  # the operator answered NO
    assert actions[-1] == "reconcile"  # reconcile runs before any resume


def test_cli_exposes_preview_and_recover():
    from musicvault.__main__ import build_parser

    parser = build_parser()
    for action in ("preview", "recover", "reconcile", "resume"):
        args = parser.parse_args(["sheet-batches", "--action", action])
        assert args.action == action
