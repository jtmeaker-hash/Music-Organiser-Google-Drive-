"""v2.2.6.3 production journal recovery regressions.

Production state (9 December 2026) after the v2.2.6.1 Sheet hotfix:

* the original v2.2.6 pilot wrote ``started`` and then ``uncertain``
  (``NameError: name 'execute_live_field_plan' is not defined``) with the exact batch digest but no
  queue scope;
* menu 62 proved read-only that all three cells still held their before values and wrote a scoped
  ``recovery_decision`` (``not_written``, ``retry_allowed=true``) for the **old** queue digest;
* a fresh queue and approval were produced, but menu 61 refused the identical batch as uncertain
  because no contract could release it.

These tests replay that exact shape against the real ``run_sheet_batches`` prepare/approve/run path,
the real executor import and a stateful fake Sheets transport. No live Sheet or Drive is touched.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from musicvault.cli.v225 import _export_root, run_sheet_batches
from musicvault.core.sheet_batch_linkage import evaluate_link, link_id_for
from musicvault.core.sheet_batch_queue import (
    JOURNAL_NAME,
    STATE_RECOVERED,
    order_queue_paths,
    queue_generation_key,
)

from tests.test_v225_rc2_integration import FakeSheets, _setup, _track

PILOT_IDS = ["FID1", "FID2"]
DECISION_SHA = "ce0ffe6df9c0e3d11beb6aef8ef6e58e682d58ef46ac9a1ecb97a756d0e9beb8"
OLD_QUEUE_SHA = "ce0f6b7d7238d761343d88be8c3dd73c6146880a84c44777854c7004e3093def"


def _two_row_library(db):
    _track(db, "FID1", title="Saving Light", bpm=170.0, key="9A", genre="Hardstyle", subgenre="Rawstyle")
    _track(db, "FID2", title="Living Fast", bpm=158.0, key="", genre="Hardstyle", subgenre="Rawstyle")


def _pilot_sheets():
    """The production pilot shape: genre/subgenre already correct, so only three cells are proposed."""
    sheets = FakeSheets()
    sheets.row(2, drive_id="FID1", genre="Hardstyle", subgenre="Rawstyle")
    sheets.row(3, drive_id="FID2", genre="Hardstyle", subgenre="Rawstyle")
    return sheets


def _prepare(config, db, sheets, *, ids=None, label="pilot"):
    return run_sheet_batches(
        config,
        db,
        action="prepare",
        selected_file_ids=ids,
        label=label,
        max_rows=25,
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


def _journal_path(config) -> Path:
    return _export_root(config) / JOURNAL_NAME


def _journal(config):
    path = _journal_path(config)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _legacy_records(queue, batch, **overrides):
    """The production journal shape: two legacy attempts and one scoped recovery decision."""
    ids = list(batch["file_ids"])
    started = {
        "approval_id": "queue-ce0f6b7d7238d761",
        "batch_id": batch["batch_id"],
        "digest": batch["digest"],
        "file_ids": ids,
        "state": "started",
        "utc": "2026-12-09T16:30:34Z",
    }
    uncertain = {
        "batch_id": batch["batch_id"],
        "detail": "NameError: name 'execute_live_field_plan' is not defined",
        "digest": batch["digest"],
        "file_ids": ids,
        "state": "uncertain",
        "utc": "2026-12-09T16:30:34Z",
    }
    decision = {
        "batch_id": batch["batch_id"],
        "decision_sha256": DECISION_SHA,
        "detail": (
            "every cell still holds its approved before value, no conflicting manifest or operation "
            "was found, and current protections permit a retry through a fresh approval"
        ),
        "digest": batch["digest"],
        "file_ids": ids,
        "kind": "recovery_decision",
        "payload_sha256": batch["digest"],
        "queue_label": "pilot",
        "queue_sha256": OLD_QUEUE_SHA,
        "retry_allowed": True,
        "row_count": batch["row_count"],
        "spreadsheet_id": queue["spreadsheet_id"],
        "state": "not_written",
        "tab": "Tracks",
        "utc": "2026-12-09T17:31:38Z",
    }
    records = [started, uncertain, decision]
    decision.update(overrides)
    return records


def _write_legacy_journal(config, records) -> str:
    text = "".join(json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n" for record in records)
    path = _journal_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return text


def _production_state(tmp_path, *, decision_overrides=None):
    """Old queue + legacy history + fresh queue + fresh approval, exactly like production."""
    from unittest.mock import patch

    config, db = _setup(tmp_path)
    _two_row_library(db)
    sheets = _pilot_sheets()
    ticks = {"n": 0}

    def _tick() -> str:
        ticks["n"] += 1
        return f"2026-12-09T16:0{ticks['n']}:00Z"

    # Two queues with identical content must stay separately identified by their generation stamp.
    with patch("musicvault.core.sheet_batch_queue._utc_iso", side_effect=_tick):
        old = _prepare(config, db, sheets)
        old_batch = old["queue"]["batches"][0]
        assert old_batch["row_count"] == 2 and old_batch["cell_count"] == 3
        legacy_text = _write_legacy_journal(
            config, _legacy_records(old["queue"], old_batch, **(decision_overrides or {}))
        )
        fresh = _prepare(config, db, sheets)
    fresh_batch = fresh["queue"]["batches"][0]
    assert fresh["queue"]["queue_sha256"] != old["queue"]["queue_sha256"]
    assert fresh_batch["batch_id"] == old_batch["batch_id"]
    assert fresh_batch["digest"] == old_batch["digest"]
    _approve(config, db, fresh["queue_path"], fresh["queue"], fresh_batch["batch_id"])
    return config, db, sheets, old, fresh, fresh_batch, legacy_text


# ------------------------------------------------------------------------------------------------
# P0: the exact production scenario reaches the real executor once
# ------------------------------------------------------------------------------------------------


def test_recovered_pilot_runs_through_the_real_executor_once(tmp_path):
    config, db, sheets, old, fresh, batch, legacy_text = _production_state(tmp_path)

    result = _run(config, db, sheets, fresh["queue_path"], batch["batch_id"])

    assert result["status"] == "executed", result
    assert result["executions"][0]["status"] == "applied_verified"
    # Exactly the three production cells, in two rows, written once.
    assert batch["cell_count"] == 3
    assert len(sheets.writes) == 1
    targets = sorted(
        item["range"] for item in sheets.writes[0]
    )
    assert targets == ["Tracks!E2", "Tracks!E3", "Tracks!F2"]
    assert (sheets.get_cell(2, 4), sheets.get_cell(2, 5), sheets.get_cell(3, 4)) == ("170", "9A", "158")
    assert result["reconciled"]["counts"]["verified_rows"] == 2
    assert result["reconciled"]["counts"]["uncertain_rows"] == 0

    # The original journal is retained byte-for-byte as a prefix.
    journal_text = _journal_path(config).read_text(encoding="utf-8")
    assert journal_text.startswith(legacy_text)
    appended = [json.loads(line) for line in journal_text[len(legacy_text):].splitlines() if line.strip()]
    assert [record.get("kind") or record.get("state") for record in appended] == [
        "recovery_link",
        "started",
        "verified",
    ]
    assert appended[0]["link_id"]
    assert appended[0]["decision_sha256"] == DECISION_SHA
    assert appended[0]["old_attempt"]["started_utc"] == "2026-12-09T16:30:34Z"
    assert appended[0]["queue_sha256"] == fresh["queue"]["queue_sha256"]
    states = [
        record.get("kind") or record.get("state")
        for record in _journal(config)
        if record.get("batch_id") == batch["batch_id"]
    ]
    assert states == ["started", "uncertain", "recovery_decision", "recovery_link", "started", "verified"]

    # The old approval is never reused and a repeated invocation writes nothing.
    writes_after_first = len(sheets.writes)
    again = _run(config, db, sheets, fresh["queue_path"], batch["batch_id"])
    assert again["status"] == "nothing_to_do"
    assert len(sheets.writes) == writes_after_first
    assert _journal_path(config).read_text(encoding="utf-8").startswith(legacy_text)


def test_legacy_attempt_without_a_recovery_decision_is_still_held(tmp_path):
    config, db = _setup(tmp_path)
    _two_row_library(db)
    sheets = _pilot_sheets()
    old = _prepare(config, db, sheets)
    batch = old["queue"]["batches"][0]
    _write_legacy_journal(
        config, _legacy_records(old["queue"], batch)[:2]  # no decision
    )
    fresh = _prepare(config, db, sheets)
    _approve(config, db, fresh["queue_path"], fresh["queue"], batch["batch_id"])

    result = _run(config, db, sheets, fresh["queue_path"], batch["batch_id"])

    assert result["status"] == "held"
    assert result["held"][0]["status"] == "needs_reconcile"
    assert "original_attempt_present" in result["held"][0]["reason"] or "decision" in result["held"][0]["reason"]
    assert sheets.writes == []
    assert not any(record.get("kind") == "recovery_link" for record in _journal(config))


# ------------------------------------------------------------------------------------------------
# P0: negative cases
# ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"state": "written_verified"},
        {"state": "partial_or_conflicting"},
        {"retry_allowed": False},
        {"decision_sha256": "not-a-digest"},
        {"digest": "0" * 64},
        {"file_ids": ["FID1"]},
        {"approval_sha256": "b" * 64},
    ],
)
def test_tampered_or_incomplete_decision_never_authorizes(tmp_path, overrides):
    config, db, sheets, old, fresh, batch, _legacy = _production_state(
        tmp_path, decision_overrides=overrides
    )

    result = _run(config, db, sheets, fresh["queue_path"], batch["batch_id"])

    assert result["status"] == "held"
    assert sheets.writes == []
    assert not any(record.get("kind") == "recovery_link" for record in _journal(config))


def test_a_changed_live_cell_holds_the_retry(tmp_path):
    config, db, sheets, old, fresh, batch, _legacy = _production_state(tmp_path)
    sheets.set_cell(2, 4, "999")  # an operator, or another tool, changed a target cell

    result = _run(config, db, sheets, fresh["queue_path"], batch["batch_id"])

    assert result["status"] == "held"
    assert sheets.writes == []
    assert "live_cells_still_before" in result["held"][0]["reason"]
    assert not any(record.get("kind") == "recovery_link" for record in _journal(config))


def test_all_after_values_are_held_and_never_replayed(tmp_path):
    config, db, sheets, old, fresh, batch, _legacy = _production_state(tmp_path)
    sheets.set_cell(2, 4, "170")
    sheets.set_cell(2, 5, "9A")
    sheets.set_cell(3, 4, "158")

    result = _run(config, db, sheets, fresh["queue_path"], batch["batch_id"])

    assert result["status"] == "held"
    assert sheets.writes == []
    assert "live_cells_still_before" in result["held"][0]["reason"]


def test_a_recovery_link_is_consumed_once(tmp_path):
    config, db, sheets, old, fresh, batch, _legacy = _production_state(tmp_path)
    records = _journal(config)
    evaluation = evaluate_link(
        queue=fresh["queue"],
        batch=batch,
        records=records,
        cell_statuses=["expected_before"] * 3,
    )
    assert evaluation["available"] is True

    from musicvault.core.sheet_batch_linkage import link_record
    from musicvault.core.sheet_batch_queue import append_journal, scoped_record

    append_journal(
        _journal_path(config), scoped_record(fresh["queue"], link_record(fresh["queue"], batch, evaluation))
    )
    result = _run(config, db, sheets, fresh["queue_path"], batch["batch_id"])

    assert result["status"] == "held"
    assert "link_not_reused" in result["held"][0]["reason"]
    assert sheets.writes == []


def test_foreign_queue_with_a_different_payload_is_not_released(tmp_path):
    config, db = _setup(tmp_path)
    _two_row_library(db)
    _track(db, "FID3", title="Other", bpm=140.0, key="8A", genre="Hardstyle", subgenre="Rawstyle")
    sheets = _pilot_sheets()
    sheets.row(4, drive_id="FID3", genre="Hardstyle", subgenre="Rawstyle")
    old = _prepare(config, db, sheets, ids=PILOT_IDS)
    batch = old["queue"]["batches"][0]
    _write_legacy_journal(config, _legacy_records(old["queue"], batch))
    other = _prepare(config, db, sheets, ids=["FID1", "FID3"])
    other_batch = other["queue"]["batches"][0]
    _approve(config, db, other["queue_path"], other["queue"], other_batch["batch_id"])

    result = _run(config, db, sheets, other["queue_path"], other_batch["batch_id"])

    # A foreign queue that reuses the batch name must not be released, blocked or contaminated by
    # another payload's history. It simply runs on its own fresh approval, with no recovery link.
    assert other_batch["digest"] != batch["digest"]
    assert result["status"] == "executed"
    assert not any(record.get("kind") == "recovery_link" for record in _journal(config))
    assert [record.get("kind") or record.get("state") for record in _journal(config)][-2:] == [
        "started",
        "verified",
    ]


# ------------------------------------------------------------------------------------------------
# P1: attempt reports, authorization action and queue ordering
# ------------------------------------------------------------------------------------------------


def test_approval_refusal_writes_a_standalone_attempt_report(tmp_path):
    config, db = _setup(tmp_path)
    _two_row_library(db)
    sheets = _pilot_sheets()
    prepared = _prepare(config, db, sheets)
    batch = prepared["queue"]["batches"][0]

    with pytest.raises(RuntimeError):
        _run(config, db, sheets, prepared["queue_path"], batch["batch_id"])

    reports = sorted(_export_root(config).glob("sheet_attempt_report_*.json"))
    assert reports, "a refusal must export its own report"
    report = json.loads(reports[-1].read_text(encoding="utf-8"))["report"]
    assert report["status"] == "pre_write_refused"
    assert report["executor_called"] is False
    assert report["transport_attempted"] is False
    assert report["scope"]["batch_id"] == batch["batch_id"]
    assert report["scope"]["queue_sha256"] == prepared["queue"]["queue_sha256"]
    assert "approval" in report["error"]
    assert sheets.writes == []


def test_successful_linked_attempt_writes_an_attempt_report(tmp_path):
    config, db, sheets, old, fresh, batch, _legacy = _production_state(tmp_path)

    _run(config, db, sheets, fresh["queue_path"], batch["batch_id"])

    report = json.loads(
        sorted(_export_root(config).glob("sheet_attempt_report_*.json"))[-1].read_text(
            encoding="utf-8"
        )
    )["report"]
    assert report["status"] == "executed"
    assert report["executor_called"] is True
    assert report["transport_attempted"] is True
    assert report["scope"]["row_count"] == 2
    assert report["scope"]["cell_count"] == 3
    assert report["wrote_sheet"] is True


def test_authorize_action_is_read_only(tmp_path):
    config, db, sheets, old, fresh, batch, legacy_text = _production_state(tmp_path)
    writes_before = len(sheets.writes)

    result = _run(config, db, sheets, fresh["queue_path"], batch["batch_id"], action="authorize")

    assert result["status"] == "authorization_read_only"
    assert result["evaluations"][0]["evaluation"]["available"] is True
    assert result["evaluations"][0]["evaluation"]["decision"]["queue_differs"] is True
    assert writes_before == len(sheets.writes) == 0
    assert _journal_path(config).read_text(encoding="utf-8") == legacy_text


def test_queue_order_parses_the_timestamp_not_the_version_prefix():
    paths = [
        Path("sheet_batch_queue_2.2.6_20261209T162905965792Z.json"),
        Path("sheet_batch_queue_2.2.6.1_20261209T173532640161Z.json"),
        Path("sheet_batch_queue_2.2.6.1_20261209T173138563298Z.json"),
        Path("sheet_batch_queue_manual.json"),
    ]
    ordered = [path.name for path in order_queue_paths(paths)]

    # A lexicographic sort puts the version 2.2.6.1 files first; the true order is by timestamp.
    assert ordered == [
        "sheet_batch_queue_manual.json",
        "sheet_batch_queue_2.2.6_20261209T162905965792Z.json",
        "sheet_batch_queue_2.2.6.1_20261209T173138563298Z.json",
        "sheet_batch_queue_2.2.6.1_20261209T173532640161Z.json",
    ]
    assert queue_generation_key(paths[1])[1] == "20261209T173532640161Z"
    assert queue_generation_key(paths[3])[0] == 0


def test_preview_names_why_provenance_is_missing(tmp_path):
    config, db = _setup(tmp_path)
    _two_row_library(db)
    sheets = _pilot_sheets()
    prepared = _prepare(config, db, sheets)
    queue = prepared["queue"]
    counts = queue["preview_counts"]
    assert counts["missing_provenance_reason"] == {
        "no_acoustic_or_durable_record_for_this_value": counts["missing_provenance"]
    }
    first = queue["batches"][0]["preview"][0]["changes"][0]
    assert first["missing_provenance"] is True
    assert first["missing_provenance_reason"] == "no_acoustic_or_durable_record_for_this_value"


def test_link_id_is_bound_to_the_exact_old_attempt_and_payload(tmp_path):
    config, db, sheets, old, fresh, batch, _legacy = _production_state(tmp_path)
    records = _journal(config)
    evaluation = evaluate_link(
        queue=fresh["queue"], batch=batch, records=records, cell_statuses=["expected_before"] * 3
    )
    recomputed = link_id_for(
        queue_sha256=fresh["queue"]["queue_sha256"],
        batch=batch,
        old_attempt=evaluation["old_attempt"],
        decision=evaluation["decision"],
    )
    assert recomputed == evaluation["link_id"]
    other = link_id_for(
        queue_sha256=fresh["queue"]["queue_sha256"],
        batch=batch,
        old_attempt={**evaluation["old_attempt"], "started_utc": "2026-12-09T18:00:00Z"},
        decision=evaluation["decision"],
    )
    assert other != evaluation["link_id"]
