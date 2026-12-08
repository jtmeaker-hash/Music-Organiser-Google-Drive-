"""v2.2.2.1 hotfix — interactive menu ↔ command integration.

Production failure (Termux, release/v2.2.2): menu option **25** (execute an approved parent plan)
called ``run_parent_route_batch_execute(..., journal=Path(...))`` while the command requires
``journal_path=``. Python raised ``TypeError: run_parent_route_batch_execute() got an unexpected
keyword argument 'journal'`` after the operator had already confirmed the plan, so the approved
batch never started. ``musicvault/cli/commands.py`` and ``musicvault/__main__.py`` always used
``journal_path``; only the interactive path was wrong.

These tests pin the fix and the surrounding integration:

* every call inside every interactive menu action binds to the real target signature, so a renamed
  keyword cannot ship again (this is the structural audit of all menu actions);
* menu option 25 asks for confirmation before doing anything, then passes the plan's exact digest,
  every planned file ID and the journal where the command expects it;
* the menu → command → executor path writes the journal, moves the file and commits local
  membership read-back;
* a tampered digest, a partial per-ID approval and a cancelled confirmation move nothing.

All Drive and Sheet surfaces are local fakes; no Google client, network or live mutation is used.
"""
from __future__ import annotations

import ast
import inspect
import json
from pathlib import Path
from unittest import mock

import pytest

import musicvault.cli.commands as commands
import musicvault.cli.menu as menu
from musicvault.core.parent_route_batch import (
    BATCH_JOURNAL_KIND,
    build_parent_route_batch_plan,
)

from tests.test_v217_parent_route_batch import (
    HS,
    NESTED,
    FakeSheet,
    _setup,
    _snapshot,
)

MENU_CALL_RESOLUTION = (menu, commands)


def _resolve_menu_callee(name: str):
    """Resolve a menu call target against the modules the menu imports from."""
    for module in MENU_CALL_RESOLUTION:
        fn = getattr(module, name, None)
        if callable(fn):
            return fn
    return None


def _menu_calls():
    """Yield ``(node, name, callable)`` for every resolvable call in the menu module."""
    tree = ast.parse(Path(menu.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            continue
        if any(isinstance(arg, ast.Starred) for arg in node.args):
            continue
        if any(keyword.arg is None for keyword in node.keywords):
            continue
        fn = _resolve_menu_callee(node.func.id)
        if fn is None:
            continue
        yield node, node.func.id, fn


def _imported_command_names() -> set:
    """Names the menu imports directly from ``musicvault.cli.commands``."""
    tree = ast.parse(Path(menu.__file__).read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and str(node.module or "").endswith("commands"):
            names.update(alias.name for alias in node.names)
    return names


def test_every_interactive_menu_call_binds_to_its_command_signature():
    """The whole menu is audited: no call may carry a keyword its command does not accept."""
    failures = []
    checked = set()
    for node, name, fn in _menu_calls():
        try:
            signature = inspect.signature(fn)
        except (TypeError, ValueError):  # builtins such as Path() expose no usable signature
            continue
        positional = [object()] * len(node.args)
        keyword = {item.arg: object() for item in node.keywords}
        try:
            signature.bind(*positional, **keyword)
        except TypeError as exc:
            failures.append(f"{name} (menu.py:{node.lineno}): {exc}")
        checked.add(name)

    assert failures == [], "menu call(s) do not match their command signature: " + "; ".join(failures)
    # The audit must not pass by checking nothing: every command imported by the menu is exercised.
    assert _imported_command_names() <= checked, _imported_command_names() - checked
    assert "run_parent_route_batch_execute" in checked
    assert len(checked) >= 25


def test_the_execute_command_takes_journal_path_not_journal():
    """Pin the argument name the interactive path must use (the v2.2.2 production failure)."""
    parameters = inspect.signature(commands.run_parent_route_batch_execute).parameters
    assert "journal_path" in parameters
    assert "journal" not in parameters


def _write_plan(tmp_path: Path, plan: dict, name: str = "parent_route_plan.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(plan, indent=2), encoding="utf-8")
    return path


def _sheet_for(file_ids):
    """The same minimal Tracks rows ``_snapshot`` builds, for the command's own re-read."""
    rows = []
    for index, fid in enumerate(file_ids):
        row = [""] * 29
        row[0], row[1], row[14] = f"Title {index}", "Artist", fid
        rows.append(row)
    return FakeSheet(rows)


def _menu_inputs(monkeypatch, values):
    """Answer the menu prompts in order through the real ``_ask``/``_confirm`` helpers."""
    answers = iter(values)
    monkeypatch.setattr("builtins.input", lambda *args, **kwargs: next(answers))


def _fake_services(monkeypatch, drive, sheet):
    monkeypatch.setattr(commands, "_resolve_drive_service", lambda config, override=None: drive)
    monkeypatch.setattr(commands, "_resolve_sheets_service", lambda config, override=None: sheet)


def _single_item_plan(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", [NESTED])})
    snapshot = _snapshot(config, db, ["f1"])
    plan = build_parent_route_batch_plan(
        config, db, drive, file_ids=["f1"], manual_snapshot=snapshot
    )
    assert [item["file_id"] for item in plan["items"]] == ["f1"]
    return config, db, drive, plan


def test_menu_option_25_executes_the_approved_plan_and_writes_the_journal(tmp_path, monkeypatch):
    """Menu confirmation → real command → real executor, with the journal read back from disk."""
    config, db, drive, plan = _single_item_plan(tmp_path)
    plan_path = _write_plan(tmp_path, plan)
    _fake_services(monkeypatch, drive, _sheet_for(["f1"]))
    monkeypatch.chdir(tmp_path)
    # plan path, journal (default), confirmation
    _menu_inputs(monkeypatch, [str(plan_path), "", "yes"])

    menu._parent_route_execute(config, db)

    journal_path = tmp_path / "musicvault_parent_route_222.jsonl"
    assert journal_path.is_file(), "the approved execution must write the journal it was given"
    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    manifest_id = f"{BATCH_JOURNAL_KIND}_{plan['plan_sha256'][:12]}"
    assert journal["kind"] == BATCH_JOURNAL_KIND
    assert journal["manifest_id"] == manifest_id
    assert journal["plan_sha256"] == plan["plan_sha256"]
    assert journal["status"] == "applied"
    assert journal["items"]["f1"]["state"] == "moved"
    assert journal["items"]["f1"]["attempts"] == 1
    assert journal["items"]["f1"]["local_membership"] == "updated"

    assert drive.moves == [("f1", HS, NESTED)]
    assert drive.forbidden_calls == []

    # Membership read-back: the remote move is committed locally by exact file ID only.
    track = db.get_track("f1")
    assert track.parent_id == HS
    assert track.is_live_source is False
    assert (db.get_rollback_manifest(manifest_id) or {}).get("status") == "applied"


def test_menu_option_25_refuses_a_digest_that_does_not_match_the_plan(tmp_path, monkeypatch):
    """The menu approves the digest it read from the file; a tampered plan must move nothing."""
    config, db, drive, plan = _single_item_plan(tmp_path)
    tampered = dict(plan)
    tampered["plan_sha256"] = "0" * 64
    plan_path = _write_plan(tmp_path, tampered)
    _fake_services(monkeypatch, drive, _sheet_for(["f1"]))
    monkeypatch.chdir(tmp_path)
    _menu_inputs(monkeypatch, [str(plan_path), "", "yes"])

    with pytest.raises(RuntimeError, match="confirm-sha256"):
        menu._parent_route_execute(config, db)

    assert drive.moves == []
    assert not (tmp_path / "musicvault_parent_route_222.jsonl").exists()


def test_menu_option_25_does_nothing_when_the_confirmation_is_declined(tmp_path, monkeypatch):
    config, db, drive, plan = _single_item_plan(tmp_path)
    plan_path = _write_plan(tmp_path, plan)
    _fake_services(monkeypatch, drive, _sheet_for(["f1"]))
    monkeypatch.chdir(tmp_path)
    _menu_inputs(monkeypatch, [str(plan_path), "", "no"])

    menu._parent_route_execute(config, db)

    assert drive.moves == []
    assert not (tmp_path / "musicvault_parent_route_222.jsonl").exists()


def test_menu_option_25_approves_exactly_the_plan_ids_with_a_signature_aware_mock(tmp_path, monkeypatch):
    """An autospec of the real command rejects any keyword the command does not accept."""
    config, db, drive = _setup(tmp_path, {})
    plan = {
        "plan_sha256": "a" * 64,
        "items": [
            {"file_id": "f1", "name": "A - B.flac", "destination_name": "Hardstyle"},
            {"file_id": "f2", "name": "C - D.flac", "destination_name": "Hardcore"},
        ],
    }
    plan_path = _write_plan(tmp_path, plan)
    spy = mock.create_autospec(commands.run_parent_route_batch_execute, return_value={})
    monkeypatch.setattr(menu, "run_parent_route_batch_execute", spy)
    monkeypatch.chdir(tmp_path)
    _menu_inputs(monkeypatch, [str(plan_path), "journal_2221.jsonl", "yes"])

    menu._parent_route_execute(config, db)

    spy.assert_called_once_with(
        config,
        db,
        plan_path=plan_path,
        confirm_sha256="a" * 64,
        approve_file_ids=["f1", "f2"],
        journal_path=Path("journal_2221.jsonl"),
    )


def test_menu_option_25_is_reachable_from_the_main_menu(tmp_path, monkeypatch):
    config, db, drive = _setup(tmp_path, {})
    routed = []
    monkeypatch.setattr(menu, "_parent_route_execute", lambda cfg, database: routed.append("25"))
    # option, the "Press ENTER" pause, then exit
    _menu_inputs(monkeypatch, ["25", "", "0"])

    menu.main_menu(config, db)

    assert routed == ["25"]


def test_the_execute_command_refuses_an_approval_set_that_differs_from_the_items(tmp_path):
    """Per-ID approval is enforced at the command layer the menu calls."""
    config, db, drive, plan = _single_item_plan(tmp_path)
    plan_path = _write_plan(tmp_path, plan)

    with pytest.raises(RuntimeError, match="approvals"):
        commands.run_parent_route_batch_execute(
            config,
            db,
            plan_path=plan_path,
            confirm_sha256=plan["plan_sha256"],
            approve_file_ids=["f1", "f2"],
            journal_path=tmp_path / "journal_2221.jsonl",
            drive_override=drive,
            sheets_override=_sheet_for(["f1"]),
        )

    assert drive.moves == []
    assert not (tmp_path / "journal_2221.jsonl").exists()
