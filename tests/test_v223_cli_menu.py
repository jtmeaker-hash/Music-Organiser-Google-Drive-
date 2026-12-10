"""v2.2.3 CLI and interactive-menu wiring.

Pins requirement 13 (one menu entry point for every primary workflow, backward-compatible numbering,
readable narrow-screen layout, every binding exercised) and requirement 14 (machine-readable progress
that never reports a stale record as an active run).

The dispatch table drives the real ``main_menu`` loop: only the command implementations are replaced,
so a broken option number, a missing branch or a wrong keyword still fails here.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from musicvault.__main__ import build_parser
from musicvault.cli import menu
from musicvault.core.master_plan import (
    MASTER_PARENT_JOURNAL_KIND,
    MASTER_SHEETS_JOURNAL_KIND,
    master_manifest_id,
)

from tests.test_v217_parent_route_batch import _setup


PAYLOAD = {
    "mode": "plan",
    "status": "applied",
    "items": [
        {
            "file_id": "f1",
            "name": "Killshot - Monster.flac",
            "destination_name": "Hardstyle",
            "destination_path": "Vault/Hardstyle",
            "folder_key": "vk:hardstyle",
            "path": "Vault/Hardstyle",
            "status": "create_on_apply",
        }
    ],
    "tasks": [{"cells": 2, "rows": 1}],
    "changes": [{"file_id": "f1", "field": "key", "to": "9A"}],
    "preview_hash": "h" * 64,
    "plan_sha256": "a" * 64,
    "proposed_folders": [
        {"folder_key": "vk:hardstyle", "path": "Vault/Hardstyle", "file_ids": ["f1"]}
    ],
    "row_count": 1,
    "metadata_field_writes": 1,
    "cell_count": 2,
    "counts": {"moved": 1},
    "report": {},
    "examples": [],
    "diagnostics": {},
}

#: option -> the command(s) that option must reach, in order.
MENU_DISPATCH = [
    ("5", ["run_master_progress"]),
    ("6", ["run_evidence_recovery_plan"]),
    ("7", ["run_evidence_recovery_apply"]),
    ("8", ["run_tempo_audit"]),
    ("9", ["run_eligibility_comparison"]),
    ("24", ["run_master_parent_plan"]),
    ("25", ["run_master_parent_execute"]),
    ("26", ["run_manual_subgenre_confirmation", "run_manual_subgenre_confirmation"]),
    ("27", ["run_master_sheet_plan"]),
    ("28", ["run_master_sheet_execute"]),
    ("29", ["run_master_sheet_rollback", "run_master_sheet_rollback"]),
    ("30", ["run_key_override"]),
    ("31", ["run_key_sync", "run_key_sync"]),
    ("32", ["run_key_recovery"]),
    ("33", ["run_key_recovery"]),
    ("34", ["run_key_recovery", "run_key_recovery"]),
    ("35", ["run_key_hold_audit"]),
    ("36", ["run_key_only_recovery", "run_key_only_recovery"]),
    ("37", ["run_hdrr_policy_audit"]),
    ("38", ["run_master_parent_reconcile"]),
    ("39", ["run_master_parent_rollback", "run_master_parent_rollback"]),
    ("40", ["run_subgenre_plan"]),
    ("41", ["run_subgenre_execute"]),
    ("42", ["run_subgenre_rollback", "run_subgenre_rollback"]),
    ("43", ["run_subgenre_dropdown"]),
    ("44", ["run_completion_dashboard"]),
    ("45", ["run_parent_route_batch_plan"]),
]

PATCHED = sorted({name for _, names in MENU_DISPATCH for name in names})


def _answers_factory(tmp_path: Path, plan_path: Path, folder_plan: Path):
    def fake_ask(prompt: str, default: str = "") -> str:
        text = str(prompt)
        if text.startswith("Folder plan JSON path"):
            return str(folder_plan)
        if "JSON path" in text or "plan path" in text:
            return str(plan_path)
        if text.startswith("Save") or "Save the plan" in text:
            return str(tmp_path / "saved_plan.json")
        if "journal" in text.lower():
            return str(tmp_path / "journal.jsonl")
        if "manifest" in text.lower():
            return "manifest_1"
        if "file ID" in text or "file IDs" in text:
            return "f1,f2"
        if "subgenre" in text.lower():
            return "Frenchcore"
        return default or "all"

    return fake_ask


def _feeder(values):
    class Feeder:
        def __init__(self) -> None:
            self.values = list(values)

        def __call__(self, prompt: str = "") -> str:
            if self.values:
                return self.values.pop(0)
            return "0"

    return Feeder()


@pytest.mark.parametrize("option,expected", MENU_DISPATCH)
def test_menu_option_dispatches_to_its_command(tmp_path, monkeypatch, option, expected):
    config, db, _drive = _setup(tmp_path, {})
    plan_path = tmp_path / "master_plan.json"
    plan_path.write_text(
        json.dumps(
            {
                "execution_mode": "master",
                "plan_sha256": "a" * 64,
                "items": [
                    {"file_id": "f1", "name": "n", "destination_name": "Hardstyle"}
                ],
                "proposed_folders": [
                    {"folder_key": "vk:hardstyle", "path": "Vault/Hardstyle", "file_ids": ["f1"]}
                ],
            }
        ),
        encoding="utf-8",
    )
    folder_plan = tmp_path / "folder_plan.json"
    folder_plan.write_text(
        json.dumps(
            {
                "preview_hash": "b" * 64,
                "items": [{"folder_key": "vk:x", "path": "Vault/X", "status": "create_on_apply"}],
            }
        ),
        encoding="utf-8",
    )

    calls: list[str] = []

    def _recorder(name: str):
        def _fn(*args, **kwargs):
            calls.append(name)
            return dict(PAYLOAD)

        return _fn

    for name in PATCHED:
        monkeypatch.setattr(menu, name, _recorder(name))
    monkeypatch.setattr(menu, "_ask", _answers_factory(tmp_path, plan_path, folder_plan))
    monkeypatch.setattr(menu, "_confirm", lambda prompt: True)
    monkeypatch.setattr(menu, "_yes", lambda prompt: True)
    monkeypatch.setattr(menu, "_pause", lambda: None)
    monkeypatch.setattr("builtins.input", _feeder([option]))

    menu.main_menu(config, db)

    assert calls == expected, f"option {option} dispatched {calls}, expected {expected}"


def test_menu_keeps_backwards_compatible_numbers_and_new_grouping(tmp_path, monkeypatch):
    """Options 24/25 stay parent organisation and 26 stays the manual subgenre confirmation."""
    config, db, _drive = _setup(tmp_path, {})
    answers = iter(["a", "0"])

    def _inputs(prompt: str = "") -> str:
        return next(answers)

    monkeypatch.setattr("builtins.input", _inputs)
    import io
    from contextlib import redirect_stdout

    buffer = io.StringIO()
    with redirect_stdout(buffer):
        menu.main_menu(config, db)
    text = buffer.getvalue()

    assert "CORE WORKFLOW" in text
    for heading in ("LIBRARY PROCESSING", "METADATA AND SHEETS", "ORGANISATION", "SYSTEM"):
        assert heading in text
    assert "24. Parent organisation preview (whole library)" in text
    assert "25. Execute approved parent plan" in text
    assert "45. Legacy bounded parent batch plan" in text
    # A narrow Termux screen must not need horizontal scrolling.
    assert max(len(line) for line in text.splitlines()) <= 80
    with db._get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM rollback_manifests").fetchone()[0] == 0


def test_master_progress_marks_stale_runs_and_exports_machine_readable_json(tmp_path, capsys):
    from musicvault.cli.v223 import run_master_progress

    config, db, _drive = _setup(tmp_path, {})
    stale_id = master_manifest_id(MASTER_PARENT_JOURNAL_KIND, "c" * 64)
    db.save_rollback_manifest(
        stale_id,
        "in_progress",
        {
            "manifest_id": stale_id,
            "kind": MASTER_PARENT_JOURNAL_KIND,
            "status": "in_progress",
            "heartbeat_utc": "2026-01-01T00:00:00Z",
            "updated_utc": "2026-01-01T00:00:00Z",
            "progress": {
                "schema": "musicvault.master_progress.v1",
                "activity": "active",
                "operation": "parent_move",
                "current_batch": 2,
                "batch_total": 4,
                "batch_size": 25,
                "completed": 30,
                "total": 60,
                "moved": 30,
                "held": 0,
                "failed": 0,
                "skipped": 0,
                "resume_available": True,
            },
        },
    )
    finished_id = master_manifest_id(MASTER_SHEETS_JOURNAL_KIND, "d" * 64)
    db.save_rollback_manifest(
        finished_id,
        "applied",
        {
            "manifest_id": finished_id,
            "kind": MASTER_SHEETS_JOURNAL_KIND,
            "status": "applied",
            "heartbeat_utc": "2026-01-01T00:00:00Z",
            "updated_utc": "2026-01-01T00:00:00Z",
            "progress": {
                "schema": "musicvault.master_progress.v1",
                "activity": "active",
                "operation": "sheet_write",
                "completed": 60,
                "total": 60,
            },
        },
    )
    export = tmp_path / "progress.json"

    report = run_master_progress(config, db, export_json=export)

    by_id = {run["manifest_id"]: run for run in report["runs"]}
    assert by_id[stale_id]["activity"] == "stale"
    assert by_id[stale_id]["resume_available"] is True
    assert by_id[finished_id]["activity"] == "finished"
    saved = json.loads(export.read_text(encoding="utf-8"))
    assert saved["schema"] == "musicvault.master_progress_report.v1"
    assert {run["manifest_id"] for run in saved["runs"]} == {stale_id, finished_id}
    assert "not an active process" in capsys.readouterr().out


CLI_ARGVS = [
    (["master-parent-plan", "--mode", "all"], "master-parent-plan"),
    (["master-parent-plan", "--legacy-eligibility"], "master-parent-plan"),
    (["master-parent-execute", "--plan", "p.json", "--confirm-sha256", "x", "--journal", "j.jsonl"], "master-parent-execute"),
    (["master-parent-reconcile", "--journal-manifest", "m"], "master-parent-reconcile"),
    (["master-parent-rollback", "--journal-manifest", "m"], "master-parent-rollback"),
    (["master-sheets-plan", "--fields", "bpm,key"], "master-sheets-plan"),
    (["master-sheets-execute", "--plan", "p.json", "--confirm-sha256", "x", "--journal", "j.jsonl"], "master-sheets-execute"),
    (["master-sheets-rollback", "--journal-manifest", "m"], "master-sheets-rollback"),
    (["master-progress"], "master-progress"),
    (["metadata-recovery-plan", "--scope", "vault"], "metadata-recovery-plan"),
    (["metadata-recovery-apply", "--plan", "p.json", "--confirm-sha256", "x"], "metadata-recovery-apply"),
    (["key-hold-audit"], "key-hold-audit"),
    (["key-only-recovery", "--apply", "--approval-hash", "h"], "key-only-recovery"),
    (["tempo-audit", "--sample-limit", "10"], "tempo-audit"),
    (["hdrr-policy-audit"], "hdrr-policy-audit"),
    (["completion-report", "--export-json", "r.json", "--export-csv", "r.csv"], "completion-report"),
    (["eligibility-compare"], "eligibility-compare"),
    (["subgenre-dropdown"], "subgenre-dropdown"),
    (["subgenre-plan", "--max-items", "5"], "subgenre-plan"),
    (["subgenre-execute", "--plan", "p.json", "--confirm-sha256", "x", "--journal", "j.jsonl"], "subgenre-execute"),
    (["subgenre-rollback", "--journal-manifest", "m"], "subgenre-rollback"),
]


@pytest.mark.parametrize("argv,command", CLI_ARGVS)
def test_every_v223_subcommand_parses(argv, command):
    args = build_parser().parse_args(argv)
    assert args.command == command


def test_legacy_one_batch_parent_command_is_still_available():
    """Requirement 13: the earlier bounded CLI path is retained unchanged."""
    args = build_parser().parse_args(
        ["parent-route-batch-plan", "--max-items", "25", "--scope", "vault"]
    )
    assert args.command == "parent-route-batch-plan"
    assert args.max_items == 25
    assert args.scope == "vault"
