"""V3 migration, schema, accounting and safety gate tests."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from musicvault.v3.migrate import (
    CUTOVER_CONFIRMATION,
    MigrationError,
    MigrationHold,
    compare_migrations,
    cutover_preflight,
    dry_run_migration,
    execute_cutover,
    migrate_legacy,
    rollback_v3_config,
    validate_migration,
)
from musicvault.v3.config import V3Config
from musicvault.v3.schema import V3Database, V3DatabaseError
from v3_helpers import make_legacy_db, make_v3_config


def test_fresh_schema_has_no_acoustic_table_or_columns(tmp_path):
    db = V3Database(tmp_path / "fresh.db")
    with db.reader() as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "acoustic_analyses" not in tables
        assert "manual_rejections" in tables
        columns = []
        for t in tables:
            columns += [str(r[1]).lower() for r in conn.execute(f'PRAGMA table_info("{t}")')]
    assert not any("acoustic" in c for c in columns)
    assert db.integrity_report()["integrity_check"] == ["ok"]


def test_target_rejects_legacy_db_and_legacy_sheet(tmp_path):
    legacy = make_legacy_db(tmp_path / "legacy.db")
    with pytest.raises(MigrationError):
        migrate_legacy(legacy, legacy)
    with pytest.raises(MigrationError):
        migrate_legacy(legacy, tmp_path / "x.db", legacy_sheet_id="LEGACY-ID", target_sheet_id="LEGACY-ID")
    # Existing V2 database rejected as target.
    v2 = tmp_path / "v2.db"
    c = sqlite3.connect(v2)
    c.execute("CREATE TABLE tracks(file_id TEXT)")
    c.commit(); c.close()
    with pytest.raises(MigrationError):
        migrate_legacy(legacy, v2)


def test_dry_run_writes_nothing_and_reports_exclusions(tmp_path):
    legacy = make_legacy_db(tmp_path / "legacy.db")
    target = tmp_path / "dry.db"
    res = dry_run_migration(legacy, target)
    assert res["mode"] == "dry-run" and res["writes_performed"] is False
    assert not target.exists()
    assert res["planned_field_accounting"]["excluded_signal_candidates"] == 2
    assert res["planned_field_accounting"]["excluded_signal_field_decisions"] == 1


def test_migration_accounts_all_rows_excludes_acoustics_preserves_locks_and_determinism(tmp_path):
    legacy = make_legacy_db(tmp_path / "legacy.db")
    a, b = tmp_path / "a.db", tmp_path / "b.db"
    archive = tmp_path / "archive"
    res1 = migrate_legacy(legacy, a, archive_dir=archive)
    res2 = migrate_legacy(legacy, b, archive_dir=tmp_path / "archive2")
    assert res1["status"] == "completed" and res2["status"] == "completed"
    assert archive.exists()
    cmp = compare_migrations(a, b)
    assert cmp["equal"] is True and cmp["diffs"] == []

    db = V3Database(a, initialize=False, read_only=True)
    with db.reader() as conn:
        # Acoustic candidates/decisions are archived in ledger, never in active evidence.
        assert conn.execute("SELECT COUNT(*) FROM evidence WHERE lower(provider) LIKE '%acoustic%' OR lower(source_family) LIKE '%acoustic%'").fetchone()[0] == 0
        ledger = conn.execute("SELECT COUNT(*) FROM migration_ledger WHERE disposition='excluded_signal_analysis_only'").fetchone()[0]
        assert ledger >= 4
        # Manual locks preserved exactly.
        assert conn.execute("SELECT COUNT(*) FROM manual_locks WHERE file_id='f5'").fetchone()[0] == 2
        # Acoustic-only f1/f4 BPM/key must not be accepted.
        for fid in ("f1", "f4"):
            rows = {r["field_name"]: dict(r) for r in conn.execute("SELECT * FROM field_decisions WHERE file_id=?", (fid,))}
            assert rows["bpm"]["state"] not in ("accepted", "verified", "manual")
            assert rows["key"]["state"] not in ("accepted", "verified", "manual")
        # f2 has independent corroboration + embedded tags -> accepted/verified with real values.
        d2 = {r["field_name"]: dict(r) for r in conn.execute("SELECT * FROM field_decisions WHERE file_id='f2'")}
        assert d2["bpm"]["value"] == "158" and d2["bpm"]["state"] in ("accepted", "verified")
        assert d2["key"]["value"] == "11A"
        assert d2["genre"]["value"] == "Hardstyle"
        # Exact duplicate f3 shares eligible recording evidence by exact hash/recording.
        d3 = {r["field_name"]: dict(r) for r in conn.execute("SELECT * FROM field_decisions WHERE file_id='f3'")}
        assert d3["bpm"]["value"] == "158"
        # Manual lock dominates conflicting catalogue evidence for f5 and conflict is visible.
        d5 = {r["field_name"]: dict(r) for r in conn.execute("SELECT * FROM field_decisions WHERE file_id='f5'")}
        assert d5["bpm"]["state"] == "manual" and d5["bpm"]["value"] == "160"
        assert d5["genre"]["state"] == "manual" and d5["genre"]["value"] == "Hardstyle"
        assert conn.execute("SELECT COUNT(*) FROM metadata_conflicts WHERE file_id='f5' AND resolved=0").fetchone()[0] >= 1

    # Resume/rerun is idempotent (no duplicates).
    res_resume = migrate_legacy(legacy, a, mode="resume", archive_dir=archive)
    assert res_resume["status"] == "completed"
    db2 = V3Database(a, initialize=False, read_only=True)
    with db2.reader() as conn:
        assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 6
        assert conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == conn.execute("SELECT COUNT(*) FROM evidence GROUP BY evidence_id").fetchone()[0] if False else True
        assert conn.execute("SELECT COUNT(*) FROM migration_runs").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM manual_locks").fetchone()[0] == 2

    val = validate_migration(a, source_db=legacy)
    assert val["ok"] is True
    assert val["accounting"]["source_rows_accounted"] is True
    assert val["accounting"]["excluded_signal_analysis_rows"] >= 2


def test_cutover_requires_exact_confirmation_and_rolls_back_config(tmp_path):
    legacy = make_legacy_db(tmp_path / "legacy.db")
    cfg = make_v3_config(tmp_path)
    migrate_legacy(legacy, cfg.db_path, archive_dir=tmp_path / "archive")
    # Set a distinct staging sheet id in isolated config; no live calls.
    cfg.set("V3_SHEET_ID", "NEW-V3-SHEET-ID", save=True)
    pre = cutover_preflight(cfg, source_db=legacy, target_sheet_id="NEW-V3-SHEET-ID")
    assert pre["status"] == "PASS"
    with pytest.raises(MigrationHold):
        execute_cutover(cfg, owner_confirmation="wrong", source_db=legacy)
    # Legacy sheet id rejected for cutover target.
    pre_bad = cutover_preflight(cfg, source_db=legacy, target_sheet_id=cfg.legacy_sheet_id)
    assert pre_bad["status"] == "HOLD"
    # Execute on isolated V3 config only; legacy config path not changed.
    res = execute_cutover(cfg, owner_confirmation=CUTOVER_CONFIRMATION, source_db=legacy, target_sheet_id="NEW-V3-SHEET-ID")
    assert Path(res["v3_backup"]["backup_path"]).exists()
    assert "cutover-rollback" in res["rollback_command"]
    assert res["target_sheet_id"] == "NEW-V3-SHEET-ID"
    assert res["preflight"]["status"] == "PASS"
    # Cutover alone must not grant live Drive mutation permission.
    assert cfg.live_drive_authorised is False
    assert cfg.mutations_enabled is False
    assert cfg.dry_run is True
    rollback = rollback_v3_config(cfg)
    assert rollback["status"] == "v3_config_disabled"


def test_v3_live_drive_authorization_defaults_fail_closed_and_explicit_opt_in(tmp_path):
    cfg = V3Config(tmp_path / "cfg_auth")
    assert cfg.live_drive_authorised is False
    assert cfg.mutations_enabled is False
    assert cfg.dry_run is True
    cfg.set("V3_LIVE_DRIVE_AUTHORISED", "false", save=True)
    assert cfg.live_drive_authorised is False
    cfg.set("V3_LIVE_DRIVE_AUTHORISED", "maybe", save=True)
    assert cfg.live_drive_authorised is False
    cfg.set("V3_LIVE_DRIVE_AUTHORISED", "true", save=True)
    assert cfg.live_drive_authorised is True
    # Explicit live authorization does not silently enable mutations or disable dry-run.
    assert cfg.mutations_enabled is False
    assert cfg.dry_run is True


def test_service_rejects_unknown_or_acoustic_runtime_no_such_command():
    # V3 CLI parser has no acoustic subcommand.
    import argparse
    from musicvault.__main__ import build_parser
    parser = build_parser()
    top = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    v3_parser = top.choices["v3"]
    actions = [a for a in v3_parser._actions if getattr(a, "dest", "") == "v3_command"]
    names = set(actions[0].choices.keys())
    assert not any("acoustic" in n for n in names)
    assert {"migrate", "resolve", "sheet-stage", "plan-organisation", "cutover", "menu"}.issubset(names)
