"""Focused integration tests for the v2.2.9 Combined Integration RC1.

Covers both command families in one installed CLI, unique menu options,
legacy/AI evidence isolation, zero side effects, and export namespace separation.
All tests run fully offline against an isolated temporary config/database.
"""
from __future__ import annotations

import ast
import hashlib
import io
import json
import pathlib
from contextlib import redirect_stdout
from typing import Iterator
from unittest.mock import patch

import pytest

from musicvault import __main__ as cli_main
from musicvault.cli.menu import _print_advanced_menu, main_menu
from musicvault.config import Config
from musicvault.db import Database
from musicvault.models import Track, TrackMetadata

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
AI_COMMANDS = ("ai-status", "ai-verify")
LEGACY_COMMANDS = ("legacy-audit", "legacy-review", "legacy-reconcile-preview")


def _make_env(tmp_path: pathlib.Path):
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg = Config(config_dir=cfg_dir)
    cfg.set("DRY_RUN", "True")
    cfg.set("ALLOW_PROVISIONAL_MOVES", "False")
    cfg.set("SOURCE_FOLDER_ID", "SRC_ROOT_000001")
    cfg.set("VAULT_FOLDER_ID", "VLT_ROOT_000001")
    cfg.set("SHEET_ID", "SHEET_ID_TEST_000001")
    db = Database(cfg.db_path)
    return cfg, db


def _add_track(db: Database, file_id: str, artist: str, title: str) -> None:
    db.save_track(
        Track(
            file_id=file_id,
            name=f"{artist} - {title}.mp3",
            size=9_000_000,
            md5=f"md5_{file_id}",
            modified_time="2026-12-01T00:00:00Z",
            parent_id="VLT_HARDSTYLE_01",
            metadata=TrackMetadata(version="v1", artist=artist, title=title, duration=210.0),
            is_live_source=False,
        )
    )


def _option_strings(parser) -> Iterator[str]:
    for action in parser._actions:
        yield from action.option_strings
    for sub in parser._subparsers._group_actions if parser._subparsers else []:
        for child in sub.choices.values():
            yield from _option_strings(child)


def test_one_parser_exposes_both_command_families_without_collision() -> None:
    parser = cli_main.build_parser()
    for command in AI_COMMANDS + LEGACY_COMMANDS:
        assert command in parser._subparsers._group_actions[0].choices

    # Preserved user-facing commands from the stable 2.2.8.1 surface.
    choices = parser._subparsers._group_actions[0].choices
    for kept in ("status", "sheet-batches", "parent-plan", "bpm-type-audit", "export-status", "setup"):
        assert kept in choices

    # Each command family keeps unique option strings and no duplicate parser names.
    for name in AI_COMMANDS + LEGACY_COMMANDS:
        options = list(_option_strings(choices[name]))
        assert len(options) == len(set(options)), f"duplicate option in {name}"

    ai_options = set(_option_strings(choices["ai-verify"]))
    legacy_options = set(_option_strings(choices["legacy-audit"]))
    # Shared flag meaning is the same on both sides; family-only flags stay separate.
    assert "--file-id" in ai_options and "--file-id" in legacy_options
    assert "--allow-network" in ai_options and "--allow-network" not in legacy_options
    assert "--live-drive" in legacy_options and "--live-drive" not in ai_options


def test_advanced_menu_options_are_unique_and_termux_width_safe() -> None:
    buf = io.StringIO()
    with redirect_stdout(buf):
        _print_advanced_menu(76)
    text = buf.getvalue()
    for number in ("66.", "67.", "68.", "69.", "70."):
        assert text.count(number) == 1, f"{number} not shown exactly once"
    for line in text.splitlines():
        assert len(line) <= 76, f"menu line exceeds 76 chars: {line!r}"


def test_both_families_run_offline_with_zero_db_mutation(tmp_path, monkeypatch) -> None:
    cfg, db = _make_env(tmp_path)
    _add_track(db, "COMBINED_FILE_0001", "Da Tweekaz", "Escape")
    _add_track(db, "COMBINED_FILE_0002", "Coone", "Dum")
    pre_sha = hashlib.sha256(pathlib.Path(cfg.db_path).read_bytes()).hexdigest()
    exp_dir = tmp_path / "exports"
    monkeypatch.setenv("MUSICVAULT_CONFIG_DIR", str(cfg.config_dir))
    monkeypatch.setenv("MUSICVAULT_DEFAULT_EXPORT_DIR", str(exp_dir))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    with patch("musicvault.services.drive.DriveService.__init__", side_effect=AssertionError("no live Drive")):
        with patch("musicvault.services.sheets.SheetsService.__init__", side_effect=AssertionError("no live Sheets")):
            assert cli_main.main(["legacy-audit", "--run-id", "combined_01", "--export-dir", str(exp_dir)]) == 0
            assert cli_main.main(["legacy-review", "--export-dir", str(exp_dir)]) == 0
            assert cli_main.main(["legacy-reconcile-preview", "--max-rows", "3", "--export-dir", str(exp_dir)]) == 0
            assert cli_main.main(["ai-status", "--export-dir", str(exp_dir)]) == 0
            assert cli_main.main(["ai-verify", "--field", "key", "--limit", "3", "--export-dir", str(exp_dir)]) == 0

    assert hashlib.sha256(pathlib.Path(cfg.db_path).read_bytes()).hexdigest() == pre_sha


def test_read_only_commands_skip_writer_lock(tmp_path, monkeypatch) -> None:
    cfg, db = _make_env(tmp_path)
    monkeypatch.setenv("MUSICVAULT_CONFIG_DIR", str(cfg.config_dir))
    monkeypatch.setenv("MUSICVAULT_DEFAULT_EXPORT_DIR", str(tmp_path / "exports"))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    def _boom(*_args, **_kwargs):
        raise AssertionError("read-only command must not take the writer lock")

    with patch.object(cli_main, "database_lock", _boom):
        assert cli_main.main(["legacy-audit", "--run-id", "lockless_01", "--export-dir", str(tmp_path / "exports")]) == 0
        assert cli_main.main(["ai-verify", "--limit", "1", "--export-dir", str(tmp_path / "exports")]) == 0


def test_export_namespaces_are_separate(tmp_path, monkeypatch) -> None:
    cfg, db = _make_env(tmp_path)
    _add_track(db, "COMBINED_EXPORT_0001", "Headhunterz", "Dragonborn")
    exp_dir = tmp_path / "exports"
    monkeypatch.setenv("MUSICVAULT_CONFIG_DIR", str(cfg.config_dir))
    monkeypatch.setenv("MUSICVAULT_DEFAULT_EXPORT_DIR", str(exp_dir))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    assert cli_main.main(["legacy-audit", "--run-id", "rc1_ns", "--export-dir", str(exp_dir)]) == 0
    assert cli_main.main(["ai-verify", "--field", "key", "--limit", "2", "--export-dir", str(exp_dir)]) == 0

    legacy_dirs = [p for p in exp_dir.iterdir() if p.is_dir() and p.name.startswith("legacy_reconciliation_")]
    assert legacy_dirs, "legacy export namespace missing"
    ai_dirs = [p for p in exp_dir.iterdir() if p.is_dir() and p.name == "ai_key_recovery_ledger"]
    assert ai_dirs, "AI export namespace missing"

    legacy_names = {p.name for p in legacy_dirs[0].iterdir()}
    ai_names = {p.name for p in ai_dirs[0].iterdir()}
    assert "audit_manifest.json" in legacy_names
    assert "field_reconciliation.json" in legacy_names
    assert not (legacy_names & {"ai_cache.json", "ai_request_ledger.jsonl"})
    assert not (ai_names & {"field_reconciliation.json", "state_registration_plan.json"})

    # Manifests must not cross-pollute: legacy has no AI evidence fields, AI keeps non-authority flags.
    legacy_manifest = json.loads((legacy_dirs[0] / "audit_manifest.json").read_text())
    assert "independent_corroboration" not in json.dumps(legacy_manifest)
    ai_manifest = json.loads((ai_dirs[0] / "last_run_manifest.json").read_text()) if (
        ai_dirs[0] / "last_run_manifest.json"
    ).exists() else None
    if ai_manifest is not None:
        assert ai_manifest.get("auto_write_authorized") is not True


def test_ai_and_legacy_modules_do_not_import_each_other() -> None:
    legacy_sources = [
        REPO_ROOT / "musicvault" / "core" / "legacy_workflow.py",
        REPO_ROOT / "musicvault" / "core" / "legacy_reconciliation.py",
        REPO_ROOT / "musicvault" / "core" / "legacy_inventory.py",
        REPO_ROOT / "musicvault" / "core" / "legacy_folder_integrity.py",
        REPO_ROOT / "musicvault" / "cli" / "legacy_review.py",
    ]
    ai_sources = [
        REPO_ROOT / "musicvault" / "core" / "ai_key_workflow.py",
        REPO_ROOT / "musicvault" / "core" / "ai_key_evidence.py",
        REPO_ROOT / "musicvault" / "core" / "openrouter_adapter.py",
        REPO_ROOT / "musicvault" / "cli" / "ai_verify.py",
    ]
    for path in legacy_sources:
        tree = ast.parse(path.read_text())
        imported = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        imported |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        assert not any("ai_key" in mod or "openrouter" in mod for mod in imported), f"{path} imports AI modules"
    for path in ai_sources:
        tree = ast.parse(path.read_text())
        imported = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        imported |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        assert not any("legacy_" in mod for mod in imported), f"{path} imports legacy modules"


def test_single_session_menu_dispatches_66_to_70(tmp_path, monkeypatch) -> None:
    cfg, db = _make_env(tmp_path)
    calls = []

    def _stub(name):
        def _inner(*_args, **_kwargs):
            calls.append(name)
            return {"status": "ok"}

        return _inner

    monkeypatch.setattr("musicvault.cli.menu.run_legacy_audit", _stub("legacy-audit"))
    monkeypatch.setattr("musicvault.cli.menu.run_legacy_review", _stub("legacy-review"))
    monkeypatch.setattr("musicvault.cli.menu.run_legacy_reconcile_preview", _stub("legacy-reconcile-preview"))
    monkeypatch.setattr("musicvault.cli.menu.run_ai_status", _stub("ai-status"))
    monkeypatch.setattr("musicvault.cli.menu.run_ai_verify", _stub("ai-verify"))

    answers = iter(
        [
            "a",  # advanced panel
            "66", "all", "no", "no", "", "",  # legacy audit + pause
            "67", "", "", "5", "",  # legacy review + pause
            "68", "state-registration", "", "3", "",  # legacy reconcile preview + pause
            "69", "no", "",  # AI status + pause
            "70", "key", "all", "3", "no", "",  # AI verify (offline preview) + pause
            "0",  # exit
        ]
    )
    with patch("builtins.input", side_effect=lambda _prompt="": next(answers)):
        main_menu(cfg, db)

    assert calls == ["legacy-audit", "legacy-review", "legacy-reconcile-preview", "ai-status", "ai-verify"]


def test_legacy_snapshot_not_written_into_export_tree(tmp_path, monkeypatch) -> None:
    cfg, db = _make_env(tmp_path)
    exp_dir = tmp_path / "exports"
    monkeypatch.setenv("MUSICVAULT_CONFIG_DIR", str(cfg.config_dir))
    monkeypatch.setenv("MUSICVAULT_DEFAULT_EXPORT_DIR", str(exp_dir))
    assert cli_main.main(["legacy-audit", "--run-id", "rc1_snapshot", "--export-dir", str(exp_dir)]) == 0
    produced = {p.suffix for p in exp_dir.rglob("*") if p.is_file()}
    assert produced <= {".json", ".csv", ".md", ".txt", ".log", ".jsonl"}
    assert not list(exp_dir.rglob("*.db"))
    assert not list(exp_dir.rglob("*.sqlite"))
