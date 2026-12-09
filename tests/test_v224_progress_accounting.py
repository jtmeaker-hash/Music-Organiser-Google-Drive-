"""v2.2.4 live-progress accounting corrections.

The v2.2.3.1 system reported whole-operation numbers. Production showed what that hides:

* the completion dashboard evaluated 2,295 tracks and reported 0 processed;
* Master Sheet planning showed heartbeats and 0 processed;
* key recovery reported 4,590 processed out of 2,295 because planning, research and apply all
  advanced the same counter;
* a refused execution was reported as completed;
* the apply stage used the library size instead of the number of approved actions.

These tests pin the corrected accounting: one denominator and one counter set per stage, stages never
summed, refusals reported as ``refused`` with their exact reason, and no fabricated percentage.

Every fixture is local: no network, no Google client, no provider call.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from musicvault.config import Config
from musicvault.core.live_progress import (
    COUNTER_FIELDS,
    STATE_CANCELLED,
    STATE_COMPLETED,
    STATE_FAILED,
    STATE_INTERRUPTED,
    STATE_REFUSED,
    STATE_STALLED,
    LiveProgress,
    operation,
    read_live_operations,
    render_live_operations,
    status_directory,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

# Every key the v2.2.3.1 reader and its consumers relied on. None of them may disappear.
LEGACY_SNAPSHOT_KEYS = {
    "schema",
    "id",
    "pid",
    "label",
    "operation",
    "state",
    "stage",
    "stage_index",
    "stages_seen",
    "started_utc",
    "updated_utc",
    "finished_utc",
    "last_progress_utc",
    "total",
    "processed",
    "percent",
    "rate_per_second",
    "eta_seconds",
    "elapsed_seconds",
    "stalled",
    "current",
    "counters",
    "flags",
    "messages",
    "detail",
    "database_writes",
}


def _cfg(tmp_path: Path) -> Config:
    cfg = Config(tmp_path)
    cfg.set("SOURCE_FOLDER_ID", "root_source")
    cfg.set("VAULT_FOLDER_ID", "root_vault")
    return cfg


class Sink:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def __call__(self, line: str) -> None:
        self.lines.append(line)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


def _progress(tmp_path: Path, sink: Sink, label: str, total: int | None) -> LiveProgress:
    return LiveProgress(
        label,
        total=total,
        write=sink,
        config=_cfg(tmp_path),
        heartbeat_seconds=0,
        stall_seconds=3600,
        min_emit_seconds=3600,
    )


# ---------------------------------------------------------------------------------------------
# Stage accounting
# ---------------------------------------------------------------------------------------------


def test_stage_denominators_are_never_summed(tmp_path):
    sink = Sink()
    progress = _progress(tmp_path, sink, "Whole library", 2295)
    progress.start()

    with progress.stage_scope("planning a Sheet write", total=2295):
        for index in range(2295):
            progress.item(f"p{index}", counters={"planned": 1})
    with progress.stage_scope("applying approved actions", total=12):
        for index in range(12):
            progress.item(f"a{index}", counters={"applied": 1})

    snapshot = progress.snapshot()
    # The operation mirrors the active (last) stage. 2295 planning items plus 12 applied actions is
    # 2307, and that number must never appear.
    assert snapshot["processed"] == 12
    assert snapshot["total"] == 12
    assert snapshot["percent"] == 100.0
    assert snapshot["stage_total"] == 12
    assert snapshot["counters"]["applied"] == 12
    frozen = {(item["name"], item["processed"], item["total"]) for item in snapshot["stages"]}
    assert ("planning a Sheet write", 2295, 2295) in frozen
    assert ("applying approved actions", 12, 12) in frozen
    assert all(item["processed"] <= item["total"] for item in snapshot["stages"])


def test_planning_research_and_apply_stages_stay_separate(tmp_path):
    sink = Sink()
    progress = _progress(tmp_path, sink, "Key recovery", None)
    progress.start()

    progress.set_stage("planning key work", total=2295)
    for index in range(2295):
        progress.item(f"plan-{index}")
    planning_processed = progress.processed
    assert planning_processed == 2295

    progress.set_stage("research queue", total=4590)
    for index in range(4590):
        progress.item(f"research-{index}")
    research_processed = progress.processed
    # The production bug: 4,590 reported as processed out of a 2,295-track library.
    assert research_processed == 4590

    progress.set_stage("applying approved keys", total=12)
    for index in range(12):
        progress.item(f"apply-{index}", counters={"applied": 1})
    snapshot = progress.snapshot()
    assert snapshot["processed"] == 12
    staged = {item["name"]: item for item in snapshot["stages"]}
    assert staged["planning key work"]["processed"] == 2295
    assert staged["research queue"]["processed"] == 4590
    assert staged["applying approved keys"]["processed"] == 12
    # No stage counter leaks into another stage's denominator.
    assert snapshot["processed"] == staged["applying approved keys"]["processed"]


def test_a_stage_can_never_process_more_than_its_total(tmp_path):
    sink = Sink()
    progress = _progress(tmp_path, sink, "Library evaluation", 10)
    progress.start()
    progress.begin_stage("evaluating tracks", total=10)
    for index in range(25):
        progress.item(f"t{index}")
    snapshot = progress.snapshot()
    assert snapshot["processed"] == 10
    assert snapshot["percent"] == 100.0
    assert snapshot["stage_overrun"] == 15
    assert any("capped at 10" in message for message in snapshot["messages"])


def test_stage_scopes_are_idempotent_for_the_same_name(tmp_path):
    sink = Sink()
    progress = _progress(tmp_path, sink, "Completion dashboard", 5)
    progress.start()
    progress.begin_stage("evaluating tracks", total=5)
    progress.item("t1")
    progress.begin_stage("evaluating tracks", total=5)
    progress.item("t2")
    snapshot = progress.snapshot()
    assert snapshot["processed"] == 2
    assert snapshot["stage_index"] == 1


# ---------------------------------------------------------------------------------------------
# Refusal
# ---------------------------------------------------------------------------------------------


def test_refused_execution_is_never_reported_as_completed(tmp_path):
    cfg = _cfg(tmp_path)
    sink = Sink()
    with operation(cfg, "Apply approved Sheet plan", write=sink, heartbeat_seconds=0) as progress:
        progress.set_total(12)
        progress.refuse("DRY_RUN must be false for a live apply", code="dry_run")

    snapshot = progress.snapshot()
    assert snapshot["state"] == STATE_REFUSED
    assert snapshot["state"] != STATE_COMPLETED
    assert snapshot["refusal_reason"] == "DRY_RUN must be false for a live apply"
    assert snapshot["refusal_code"] == "dry_run"
    assert snapshot["counters"]["refused"] == 1
    assert "REFUSED: DRY_RUN must be false" in sink.text

    report = read_live_operations(cfg)
    entry = report["operations"][0]
    assert entry["state"] == STATE_REFUSED
    assert entry["refused"] is True
    text = render_live_operations(report)
    assert "REFUSED" in text
    assert "DRY_RUN must be false for a live apply" in text


def test_finish_after_a_refusal_cannot_flip_it_to_completed(tmp_path):
    sink = Sink()
    progress = _progress(tmp_path, sink, "Master Sheet plan", 100)
    progress.start()
    progress.refuse("approval digest mismatch", code="digest_mismatch")
    progress.finish()  # the default status is completed; the refusal must win
    snapshot = progress.snapshot()
    assert snapshot["state"] == STATE_REFUSED
    assert snapshot["refusal_reason"] == "approval digest mismatch"
    assert "completed" not in sink.text.split("⚠")[-1]


def test_cancelled_and_refused_stay_distinct_in_the_reader(tmp_path):
    cfg = _cfg(tmp_path)
    sink = Sink()
    with operation(cfg, "Refused op", write=sink, heartbeat_seconds=0) as refused:
        refused.refuse("approval required", code="approval_required")
    with operation(cfg, "Cancelled op", write=sink, heartbeat_seconds=0) as cancelled:
        cancelled.cancel("operator declined")

    states = {item["label"]: item["state"] for item in read_live_operations(cfg)["operations"]}
    assert states["Refused op"] == STATE_REFUSED
    assert states["Cancelled op"] == STATE_CANCELLED


# ---------------------------------------------------------------------------------------------
# Denominators and apply accounting
# ---------------------------------------------------------------------------------------------


def test_apply_stage_counts_approved_actions_not_library_size(tmp_path):
    sink = Sink()
    progress = _progress(tmp_path, sink, "Approved Sheet apply", 2295)
    progress.start()
    progress.begin_stage("applying approved actions", total=12)
    for index in range(12):
        progress.item(f"row-{index}", counters={"applied": 1})
    snapshot = progress.snapshot()
    assert snapshot["processed"] == 12
    assert snapshot["total"] == 12
    assert snapshot["stage_total"] == 12
    assert snapshot["percent"] == 100.0
    assert snapshot["processed"] != 2295
    assert snapshot["counters"]["applied"] == 12
    assert snapshot["stage_counters"]["applied"] == 12


def test_zero_processed_reports_the_real_total_and_no_false_completion(tmp_path):
    sink = Sink()
    progress = _progress(tmp_path, sink, "Completion dashboard", 2295)
    progress.start()
    progress.finish()
    snapshot = progress.snapshot()
    assert snapshot["processed"] == 0
    assert snapshot["total"] == 2295
    assert snapshot["percent"] is None
    assert snapshot["eta_seconds"] is None
    assert "0 processed/2295" in sink.text
    assert "100%" not in sink.text


def test_set_stage_total_validates_and_clears(tmp_path):
    sink = Sink()
    progress = _progress(tmp_path, sink, "Stage totals", 100)
    progress.start()
    progress.set_stage_total(12)
    assert progress.snapshot()["stage_total"] == 12
    progress.set_stage_total(-5)
    assert progress.snapshot()["total"] is None
    progress.set_stage_total(7)
    assert progress.snapshot()["total"] == 7
    assert progress.snapshot()["stage_total"] == 7


def test_stage_percent_is_unknown_until_a_positive_measurement(tmp_path):
    sink = Sink()
    progress = _progress(tmp_path, sink, "Stage percent", 10)
    progress.start()
    progress.begin_stage("evaluating", total=10)
    assert progress.stage_percent is None
    assert progress.snapshot()["stage_percent"] is None
    progress.item("t1")
    assert progress.stage_percent == 10.0
    progress.set_stage_total(4)
    assert progress.stage_percent == 25.0


def test_planned_applied_and_refused_are_first_class_counters(tmp_path):
    sink = Sink()
    progress = _progress(tmp_path, sink, "Counters", 5)
    progress.start()
    progress.item("t1", counters={"planned": 1, "eligible": 1})
    progress.set_counters(applied=3, refused=1)
    snapshot = progress.snapshot()
    for name in ("planned", "applied", "refused"):
        assert name in COUNTER_FIELDS
        assert name in snapshot["counters"]
    assert snapshot["counters"]["planned"] == 1
    assert snapshot["counters"]["applied"] == 3
    assert snapshot["counters"]["refused"] == 1
    text = render_live_operations(
        {
            "available": True,
            "active": 0,
            "operations": [dict(snapshot, active=False, stage_total=None)],
            "directory": "",
        }
    )
    assert "planned=1" in text
    assert "applied=3" in text


# ---------------------------------------------------------------------------------------------
# Compatibility and the other terminal states
# ---------------------------------------------------------------------------------------------


def test_snapshot_keeps_every_legacy_key_and_adds_the_stage_view(tmp_path):
    sink = Sink()
    progress = _progress(tmp_path, sink, "Compatibility", 4)
    progress.start()
    progress.begin_stage("evaluating", total=4)
    progress.item("t1")
    snapshot = progress.snapshot()
    assert LEGACY_SNAPSHOT_KEYS <= set(snapshot)
    assert {"stage_total", "stage_processed", "stage_counters", "stages", "refusal_reason"} <= set(
        snapshot
    )
    # The record a second terminal reads is valid JSON with the same schema.
    path = status_directory(_cfg(tmp_path)) / "probe.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(snapshot), encoding="utf-8")
    assert json.loads(path.read_text(encoding="utf-8"))["schema"] == snapshot["schema"]


def test_interrupted_failed_and_stalled_states_are_unchanged(tmp_path):
    cfg = _cfg(tmp_path)
    sink = Sink()

    with pytest.raises(RuntimeError):
        with operation(cfg, "Failing op", write=sink, heartbeat_seconds=0) as failing:
            failing.begin_stage("working", total=3)
            failing.item("t1")
            raise RuntimeError("provider exploded")
    assert failing.snapshot()["state"] == STATE_FAILED
    assert failing.snapshot()["stages"][-1]["state"] == STATE_FAILED

    with pytest.raises(KeyboardInterrupt):
        with operation(cfg, "Interrupted op", write=sink, heartbeat_seconds=0) as interrupted:
            with interrupted.stage_scope("working", total=3):
                interrupted.item("t1")
                raise KeyboardInterrupt
    assert interrupted.snapshot()["state"] == STATE_INTERRUPTED
    assert interrupted.snapshot()["stages"][-1]["finished_utc"]

    stalled = LiveProgress(
        "Stalled op",
        total=10,
        write=sink,
        config=cfg,
        heartbeat_seconds=0,
        stall_seconds=0.0,
        min_emit_seconds=3600,
    )
    stalled.start()
    stalled.begin_stage("waiting on provider", total=10)
    assert stalled.stalled is True
    assert stalled.snapshot()["stage_total"] == 10
