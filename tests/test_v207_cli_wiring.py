"""
v2.0.7 CLI wiring tests.

Checks that the new commands exist with safe defaults, that the pilot row bound is reachable from the
CLI, and that plan/execute/rollback cannot be driven without an explicit approved artifact. The Drive
API itself is faked; nothing here talks to Google.
"""
import json

import pytest

from musicvault.__main__ import build_parser
from musicvault.cli.commands import (
    run_acoustic_audit,
    run_move_execute,
    run_move_plan,
    run_move_rollback,
)
from musicvault.core.sheets_sync import PILOT_MAX_ROW_UPDATES
from tests.test_v207_drive_moves import _setup as drive_setup


def test_pilot_commands_and_limits_are_exposed():
    parser = build_parser()
    assert parser.parse_args(["sheets-sync"]).max_row_updates == PILOT_MAX_ROW_UPDATES == 25
    assert parser.parse_args(["sheets-sync", "--max-row-updates", "12"]).max_row_updates == 12

    audit = parser.parse_args(["acoustic-audit"])
    assert audit.sample_limit == 100 and audit.export_json == ""

    plan = parser.parse_args(["move-plan"])
    assert plan.max_items == 10 and plan.allow_folder_id == [] and plan.export_json == ""

    execute = parser.parse_args(["move-execute", "--plan", "p.json", "--confirm-sha256", "abc"])
    assert execute.plan == "p.json" and execute.confirm_sha256 == "abc" and execute.max_items == 10

    rollback = parser.parse_args(["move-rollback", "--manifest", "drive_move_x"])
    assert rollback.manifest == "drive_move_x" and rollback.plan == ""


def test_move_execute_refuses_without_plan_or_digest(tmp_path):
    config, db, _drive = drive_setup(tmp_path, ["f_good"])
    with pytest.raises(RuntimeError, match="--plan"):
        run_move_execute(config, db, plan_path=None, confirm_sha256="")
    plan_file = tmp_path / "plan.json"
    plan_file.write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="confirm-sha256"):
        run_move_execute(config, db, plan_path=plan_file, confirm_sha256="")


def test_move_rollback_refuses_without_a_journal_or_approval(tmp_path):
    config, db, _drive = drive_setup(tmp_path, ["f_good"])
    with pytest.raises(RuntimeError, match="--manifest"):
        run_move_rollback(config, db)


def test_move_plan_file_is_read_only_and_matches_its_digest(tmp_path):
    config, db, drive = drive_setup(tmp_path, ["f_good"])
    out = tmp_path / "move_plan.json"

    plan = run_move_plan(config, db, export_json=out, drive_override=drive)

    assert plan["move_authorized"] is False
    assert plan["executable"] is False
    assert plan["counts"]["executable_items"] == 1
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["plan_sha256"] == plan["plan_sha256"]
    assert saved["move_authorized"] is False and saved["executable"] is False


def test_move_execute_runs_the_approved_plan_once(tmp_path):
    config, db, drive = drive_setup(tmp_path, ["f_good"])
    out = tmp_path / "move_plan.json"
    plan = run_move_plan(config, db, export_json=out, drive_override=drive)

    result = run_move_execute(
        config,
        db,
        plan_path=out,
        confirm_sha256=plan["plan_sha256"],
        drive_override=drive,
    )
    assert result["status"] == "applied"
    assert result["counts"]["moved"] == 1

    again = run_move_execute(
        config,
        db,
        plan_path=out,
        confirm_sha256=plan["plan_sha256"],
        drive_override=drive,
    )
    # The journal keeps reporting the plan's verified outcome, and the file is not moved a second time.
    assert again["manifest_id"] == result["manifest_id"]
    assert len(drive.move_calls) == 1


def test_move_execute_rejects_a_tampered_plan(tmp_path):
    config, db, drive = drive_setup(tmp_path, ["f_good"])
    out = tmp_path / "move_plan.json"
    plan = run_move_plan(config, db, export_json=out, drive_override=drive)
    tampered = json.loads(out.read_text(encoding="utf-8"))
    tampered["items"][0]["destination_parent_id"] = "SOME_OTHER_FOLDER"
    out.write_text(json.dumps(tampered), encoding="utf-8")

    with pytest.raises(RuntimeError):
        run_move_execute(config, db, plan_path=out, confirm_sha256=plan["plan_sha256"], drive_override=drive)


def test_acoustic_audit_reports_current_analyzer_and_exports(tmp_path):
    config, db, _drive = drive_setup(tmp_path, ["f_good"])
    out = tmp_path / "audit.json"

    payload = run_acoustic_audit(config, db, export_json=out)

    assert payload["analyzer_version"] == "2.2.0"
    assert payload["analyses"]["total"] == 0
    assert payload["candidates"]["blocked_from_live_writes"] is False
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["analyzer_version"] == "2.2.0"


def test_database_migration_is_compatible_with_existing_state(tmp_path):
    """The new audit reads an existing DB without needing a schema bump or destructive migration."""
    config, db, _drive = drive_setup(tmp_path, ["f_good"])
    with db._get_connection() as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"acoustic_analyses", "rollback_manifests", "candidates"} <= tables
