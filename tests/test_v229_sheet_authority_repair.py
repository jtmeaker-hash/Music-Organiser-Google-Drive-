"""v2.2.9 RC3 / Local v0.3.0 Sheet Authority Repair acceptance & regression suite.

Exercises the real master-sheets-plan -> immutable exported JSON -> master-sheets-execute ->
execute_approved_tracks_writes -> ControlledSheetsService -> master-sheets-rollback pipeline
over an API-shaped Google Sheets v4 fake transport storing distinct ``userEnteredValue`` structs.

Zero live network calls, zero live Sheet/Drive writes, zero production credentials or paths.
"""
from __future__ import annotations

import json
import math
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from musicvault.cli.v223 import (
    run_master_sheet_execute,
    run_master_sheet_plan,
    run_master_sheet_rollback,
)
from musicvault.config import Config
from musicvault.core.artist_rules import ensure_default_artist_rules
from musicvault.core.field_contract import (
    HOLD_KEY_RECOVERY_CONFLICT,
    HOLD_TEMPO_CONFLICT,
)
from musicvault.core.library_authority import load_authority_records
from musicvault.core.master_sheets import (
    MASTER_SHEET_PLAN_LEGACY_VERSION,
    MASTER_SHEET_PLAN_VERSION,
    build_master_sheet_plan,
    compute_master_sheet_sha256,
    execute_master_sheet_plan,
)
from musicvault.core.metadata_reconciliation import (
    CATEGORY_ACCEPTED,
    CATEGORY_CONFLICT,
    _classify,
    build_metadata_reconciliation,
    build_sheet_authority_reconciliation,
    compare_sheet_plans,
)
from musicvault.core.sheet_live import build_live_field_plan, read_sheet_snapshot
from musicvault.core.sheets_sync import (
    PreWriteRefusalError,
    execute_approved_tracks_writes,
    normalize_bpm_write_value,
    rollback_sheets_manifest,
    serialize_cell_value,
)
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata
from musicvault.services.sheets import ControlledSheetsService, SheetsService

from tests.test_v2281_typed_bpm_repair_preflight_hotfix import (
    FakeGoogleSheetsV4ApiService,
    HEADERS,
)


def _wrap_services(fake_api: FakeGoogleSheetsV4ApiService) -> Tuple[SheetsService, ControlledSheetsService]:
    """Bind REAL SheetsService and ControlledSheetsService onto the API-shaped fake transport."""
    ro = object.__new__(SheetsService)
    ro.service = fake_api
    ctrl = object.__new__(ControlledSheetsService)
    ctrl.service = fake_api
    return ro, ctrl


def _setup_env(tmp_path: Path, *, disabled: str = "sonovault") -> Tuple[Config, Database]:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / ".env").write_text(
        "SOURCE_FOLDER_ID=SRC_ROOT\n"
        "VAULT_FOLDER_ID=VAULT_ROOT\n"
        "SHEET_ID=SHEET_REPAIR_TEST\n"
        "DRY_RUN=True\n"
        f"DISABLED_RESEARCH_PROVIDERS={disabled}\n"
        "TERMS_CLEARED_PROVIDERS=discogs,musicbrainz,local_acoustic\n",
        encoding="utf-8",
    )
    cfg = Config(config_dir=cfg_dir)
    db = Database(cfg.db_path)
    ensure_default_artist_rules(db)
    return cfg, db


def _seed_track(
    db: Database,
    fid: str,
    name: str,
    *,
    artist: str = "Artist",
    title: str = "",
    duration: float = 200.0,
    embedded_bpm: str = "",
    embedded_key: str = "",
    embedded_genre: str = "",
    acoustic_bpm: Optional[float] = None,
    acoustic_raw_bpm: Optional[float] = None,
    acoustic_key: str = "",
    acoustic_key_conf: str = "",
    analyzer_version: str = "2.2.0",
    candidates: Optional[List[Candidate]] = None,
) -> Track:
    tr = Track(
        file_id=fid,
        name=name,
        parent_id="SRC_ROOT",
        is_live_source=True,
        metadata=TrackMetadata(
            artist=artist,
            title=title or name,
            duration=duration,
            version="v1",
            embedded_bpm=embedded_bpm,
            embedded_key=embedded_key,
            embedded_genre=embedded_genre,
            identity_origin="embedded",
            identity_confidence="verified_embedded",
        ),
    )
    db.save_track(tr)
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO root_membership"
            "(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
            "VALUES ('source', 'SRC_ROOT', ?, 'SRC_ROOT', ?, 'scan1', 0)",
            (fid, json.dumps([name])),
        )
        conn.execute(
            "UPDATE tracks SET research_status='success', research_attempts=1, "
            "research_version='v1', research_incomplete=0 WHERE file_id=?",
            (fid,),
        )
        if acoustic_bpm is not None or acoustic_key:
            raw_b = float(acoustic_raw_bpm if acoustic_raw_bpm is not None else acoustic_bpm) if acoustic_bpm is not None else None
            conn.execute(
                "INSERT OR REPLACE INTO acoustic_analyses("
                "file_id, content_version, status, raw_bpm, bpm, bpm_confidence, octave_corrected, "
                "bpm_prominence, bpm_window_spread, key, key_confidence, analyzer_version, embedded_bpm_ref, embedded_key_ref) "
                "VALUES (?, 'v1', 'completed', ?, ?, ?, 0, 4.5, 0.25, ?, ?, ?, ?, ?)",
                (
                    fid,
                    raw_b,
                    int(round(acoustic_bpm)) if acoustic_bpm is not None else None,
                    "MEDIUM" if acoustic_bpm is not None else "",
                    acoustic_key or None,
                    acoustic_key_conf or ("MEDIUM" if acoustic_key else ""),
                    analyzer_version,
                    embedded_bpm,
                    embedded_key,
                ),
            )
    cands = list(candidates or [])
    if acoustic_bpm is not None or acoustic_key:
        cands.append(
            Candidate(
                provider="Local Acoustic DSP",
                source_family="local_acoustic",
                title=title or name,
                artists=[artist],
                duration=duration,
                bpm=acoustic_bpm,
                key=acoustic_key or None,
                verification="Duration supported",
                match_confidence="exact",
                content_version="v1",
                source_metadata={
                    "analyzer_version": analyzer_version,
                    "bpm_confidence": "MEDIUM" if acoustic_bpm is not None else "",
                    "key_confidence": acoustic_key_conf or ("MEDIUM" if acoustic_key else ""),
                },
            )
        )
    if cands:
        db.save_candidates(fid, cands, content_version="v1")
    return tr


def _seed_decision(db: Database, fid: str, field: str, value: str, *, level: str, state: str, reason: str = "seeded") -> None:
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO field_decisions"
            "(file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES (?, ?, ?, ?, ?, ?, '2026-12-09T02:43:39Z')",
            (fid, field, value, level, state, reason),
        )


# ---------------------------------------------------------------------------
# Group A: End-to-End Typed BPM Contract (master-sheets-plan -> execute -> rollback)
# ---------------------------------------------------------------------------


def test_master_plan_to_execute_to_rollback_typed_bpm_end_to_end(tmp_path):
    cfg, db = _setup_env(tmp_path)
    api = FakeGoogleSheetsV4ApiService()
    ro, ctrl = _wrap_services(api)

    # Row 2: blank BPM -> integer 155 + blank Key -> string "8A" + blank Genre -> string "Hardstyle"
    _seed_track(
        db,
        "FID_NEW_INT",
        "NewTrack.wav",
        artist="Headhunterz",
        title="NewTrack",
        acoustic_bpm=155.0,
        acoustic_key="8A",
        acoustic_key_conf="HIGH",
        candidates=[
            Candidate(
                provider="Discogs release",
                source_family="discogs",
                title="NewTrack",
                artists=["Headhunterz"],
                duration=200.0,
                genre=["Hardstyle"],
                verification="Duration supported",
                match_confidence="exact",
                genre_evidence_kind="recording_specific",
                content_version="v1",
            )
        ],
    )
    api.add_track_row(2, "FID_NEW_INT", "NewTrack.wav", genre="", subgenre="", bpm="", key="")

    # Row 3: existing known-correct BPM stored as STRING "170" -> guarded type-only repair to int 170
    _seed_track(db, "FID_REPAIR_STR", "RepairTrack.wav", artist="Sefa", title="RepairTrack", acoustic_bpm=170.0)
    api.add_track_row(3, "FID_REPAIR_STR", "RepairTrack.wav", genre="Hardcore", bpm="170")

    # Row 4: existing BPM ALREADY stored as NUMBER 150 -> no-op
    _seed_track(db, "FID_ALREADY_NUM", "NumTrack.wav", artist="Wildstylez", title="NumTrack", acoustic_bpm=150.0)
    api.add_track_row(4, "FID_ALREADY_NUM", "NumTrack.wav", genre="Hardstyle", bpm=150)

    # Row 5: unverified historical text BPM "140" with NO matching engine BPM -> NOT arbitrarily converted
    _seed_track(db, "FID_HIST_TEXT", "HistTrack.wav", artist="UnknownArtist", title="HistTrack")
    api.add_track_row(5, "FID_HIST_TEXT", "HistTrack.wav", genre="Techno", bpm="140")

    # Row 6: formula cell in BPM -> protected, NEVER overwritten
    _seed_track(db, "FID_FORMULA", "FormulaTrack.wav", artist="Sub Zero", title="FormulaTrack", acoustic_bpm=155.0)
    api.add_track_row(6, "FID_FORMULA", "FormulaTrack.wav", genre="Hardstyle", bpm="=150+5")

    # Row 7: protected range in BPM -> protected, NEVER overwritten
    _seed_track(db, "FID_PROTECTED", "ProtectedTrack.wav", artist="DBSTF", title="ProtectedTrack", acoustic_bpm=155.0)
    api.add_track_row(7, "FID_PROTECTED", "ProtectedTrack.wav", genre="Hardstyle", bpm="")
    api.protected_by_tab["Tracks"].append(
        {"range": {"startRowIndex": 6, "endRowIndex": 7, "startColumnIndex": 4, "endColumnIndex": 5}}
    )

    # Row 8: manually locked string BPM "152" -> NEVER touched by type-only repair
    _seed_track(db, "FID_LOCKED_STR", "LockedTrack.wav", artist="Ran-D", title="LockedTrack", acoustic_bpm=152.0)
    db.set_manual_field_lock("FID_LOCKED_STR", "bpm", "152", source="manual")
    api.add_track_row(8, "FID_LOCKED_STR", "LockedTrack.wav", genre="Hardstyle", bpm="152")

    plan_path = tmp_path / "master_plan.json"
    journal_path = tmp_path / "master_journal.json"

    plan = run_master_sheet_plan(
        cfg, db, fields="all", export_json=plan_path, sheets_override=ro
    )
    assert plan["plan_version"] == MASTER_SHEET_PLAN_VERSION
    assert plan["plan_format"] == "typed_v2"
    assert plan["typed_bpm_contract"] is True
    assert plan["value_input_option"] == "RAW"
    assert plan["executable"] is False and plan["move_authorized"] is False
    assert plan["plan_sha256"] == compute_master_sheet_sha256(plan)

    planned_ids = [r["file_id"] for r in plan["rows"]]
    assert "FID_NEW_INT" in planned_ids
    assert "FID_REPAIR_STR" in planned_ids
    assert "FID_ALREADY_NUM" not in planned_ids
    assert "FID_HIST_TEXT" not in planned_ids
    assert "FID_FORMULA" not in planned_ids
    assert "FID_PROTECTED" not in planned_ids
    assert "FID_LOCKED_STR" not in planned_ids

    # Counts keep new metadata writes, type-only repairs, and supporting review cells strictly separate
    assert plan["metadata_field_writes"] == 3  # bpm + key + genre on row 2
    assert plan["type_only_repair_writes"] == 1  # text "170" -> number 170 on row 3
    assert len(plan["bpm_type_only_repairs"]) == 1

    # Verify explicit typed cell_writes on exported immutable JSON
    exported = json.loads(plan_path.read_text(encoding="utf-8"))
    row2 = next(r for r in exported["rows"] if r["file_id"] == "FID_NEW_INT")
    bpm_cw = next(c for c in row2["cell_writes"] if c["range"] == "Tracks!E2")
    key_cw = next(c for c in row2["cell_writes"] if c["range"] == "Tracks!F2")
    genre_cw = next(c for c in row2["cell_writes"] if c["range"] == "Tracks!C2")
    assert bpm_cw["value_type"] == "number" and bpm_cw["before_value_type"] == "empty" and bpm_cw["type_only_repair"] is False
    assert key_cw["value_type"] == "string" and genre_cw["value_type"] == "string"

    row3 = next(r for r in exported["rows"] if r["file_id"] == "FID_REPAIR_STR")
    rep_cw = next(c for c in row3["cell_writes"] if c["range"] == "Tracks!E3")
    assert rep_cw["value_type"] == "number" and rep_cw["before_value_type"] == "string" and rep_cw["type_only_repair"] is True
    assert len(row3["cell_writes"]) == 1  # repair touches ONLY the BPM cell, not review columns

    # Execute from immutable exported JSON through real CLI executor & ControlledSheetsService
    exec_res = run_master_sheet_execute(
        cfg,
        db,
        plan_path=plan_path,
        confirm_sha256=exported["plan_sha256"],
        journal_path=journal_path,
        sheets_override=ro,
        controlled_sheets_override=ctrl,
        show_progress=False,
    )
    assert exec_res["status"] == "applied"
    assert exec_res["counts"]["rows_written"] == 2
    assert exec_res["counts"]["metadata_fields_written"] == 3
    assert exec_res["counts"]["type_only_repairs_written"] == 1

    # Verify wire transport emitted RAW Python int for BPM and str for key/genre/review cells
    assert api.wire_writes
    wire_by_range = {
        entry["range"]: entry["values"][0][0]
        for batch in api.wire_writes
        for entry in batch["data"]
    }
    assert all(batch["valueInputOption"] == "RAW" for batch in api.wire_writes)
    assert type(wire_by_range["Tracks!E2"]) is int and wire_by_range["Tracks!E2"] == 155
    assert type(wire_by_range["Tracks!E3"]) is int and wire_by_range["Tracks!E3"] == 170
    assert type(wire_by_range["Tracks!F2"]) is str and wire_by_range["Tracks!F2"] == "8A"
    assert type(wire_by_range["Tracks!C2"]) is str and wire_by_range["Tracks!C2"] == "Hardstyle"

    # Verify raw Google Sheets userEnteredValue storage types!
    assert api.uev(2, 4) == {"numberValue": 155}
    assert api.uev(3, 4) == {"numberValue": 170}
    assert api.uev(2, 5) == {"stringValue": "8A"}
    assert api.uev(2, 2) == {"stringValue": "Hardstyle"}
    # Guarded cells untouched
    assert api.uev(4, 4) == {"numberValue": 150}
    assert api.uev(5, 4) == {"stringValue": "140"}
    assert api.uev(6, 4) == {"formulaValue": "=150+5"}
    assert api.uev(7, 4) == {}
    assert api.uev(8, 4) == {"stringValue": "152"}

    # Master rollback restores exact prior types: E2 -> empty, E3 -> exact string "170", F2/C2 -> empty!
    rb_preview = run_master_sheet_rollback(
        cfg, db, manifest_id=exec_res["manifest_id"], sheets_override=ro, controlled_sheets_override=ctrl
    )
    rb_apply = run_master_sheet_rollback(
        cfg,
        db,
        manifest_id=exec_res["manifest_id"],
        confirm_sha256=rb_preview["plan_sha256"],
        sheets_override=ro,
        controlled_sheets_override=ctrl,
    )
    assert rb_apply["apply"]["status"] == "applied"
    assert api.uev(2, 4) == {}
    assert api.uev(3, 4) == {"stringValue": "170"}
    assert api.uev(2, 5) == {}
    assert api.uev(2, 2) == {}


def test_type_tamper_stale_v1_plan_and_invalid_bpm_are_refused(tmp_path):
    cfg, db = _setup_env(tmp_path)
    api = FakeGoogleSheetsV4ApiService()
    ro, ctrl = _wrap_services(api)

    _seed_track(db, "FID_T1", "Track1.wav", artist="Artist", title="Track1", acoustic_bpm=155.0)
    api.add_track_row(2, "FID_T1", "Track1.wav", genre="Hardstyle", bpm="")
    plan_path = tmp_path / "p.json"
    plan = run_master_sheet_plan(cfg, db, fields="bpm", export_json=plan_path, sheets_override=ro)

    # 1. Tampering value_type or type_only_repair invalidates canonical plan_sha256
    tampered_type = json.loads(json.dumps(plan))
    tampered_type["rows"][0]["cell_writes"][0]["value_type"] = "string"
    assert compute_master_sheet_sha256(tampered_type) != plan["plan_sha256"]
    tampered_path = tmp_path / "tampered.json"
    tampered_path.write_text(json.dumps(tampered_type), encoding="utf-8")
    with pytest.raises(RuntimeError, match="confirm-sha256"):
        run_master_sheet_execute(
            cfg, db, plan_path=tampered_path, confirm_sha256=plan["plan_sha256"],
            journal_path=tmp_path / "j1.json", sheets_override=ro, controlled_sheets_override=ctrl, show_progress=False,
        )

    tampered_flag = json.loads(json.dumps(plan))
    tampered_flag["rows"][0]["cell_writes"][0]["type_only_repair"] = True
    assert compute_master_sheet_sha256(tampered_flag) != plan["plan_sha256"]

    # 2. Stale untyped v1 master plan is refused BEFORE any write
    legacy_v1 = json.loads(json.dumps(plan))
    legacy_v1["plan_version"] = MASTER_SHEET_PLAN_LEGACY_VERSION
    for cw in legacy_v1["rows"][0]["cell_writes"]:
        cw.pop("value_type", None)
        cw.pop("before_value_type", None)
        cw.pop("type_only_repair", None)
    legacy_v1["plan_sha256"] = compute_master_sheet_sha256(legacy_v1)
    legacy_path = tmp_path / "legacy_v1.json"
    legacy_path.write_text(json.dumps(legacy_v1), encoding="utf-8")
    with pytest.raises(RuntimeError, match="stale untyped master plan"):
        run_master_sheet_execute(
            cfg, db, plan_path=legacy_path, confirm_sha256=legacy_v1["plan_sha256"],
            journal_path=tmp_path / "j2.json", sheets_override=ro, controlled_sheets_override=ctrl, show_progress=False,
        )
    assert len(api.wire_writes) == 0

    # 3. Integer BPM payload enforcement refuses bool, non-finite, float, non-numeric, out-of-range
    for bad in (True, False, float("nan"), float("inf"), "155.5", "abc", "", 10, 999):
        with pytest.raises((PreWriteRefusalError, ValueError)):
            if bad == "":
                normalize_bpm_write_value(bad)
            else:
                serialize_cell_value(bad, field="bpm", value_type="number")
    assert serialize_cell_value("155", field="bpm", value_type="number") == 155
    assert type(serialize_cell_value("155", field="bpm", value_type="number")) is int


def test_raw_type_mismatch_and_unknown_type_readback_never_certify_written(tmp_path):
    # Case 1: transport corrupts written BPM to string -> verification mismatch -> NOT written
    cfg1, db1 = _setup_env(tmp_path / "c1")
    api1 = FakeGoogleSheetsV4ApiService()
    api1.corrupt_bpm_to_string = True
    ro1, ctrl1 = _wrap_services(api1)
    _seed_track(db1, "FID_CORRUPT", "Corrupt.wav", artist="Artist", title="Corrupt", acoustic_bpm=155.0)
    api1.add_track_row(2, "FID_CORRUPT", "Corrupt.wav", genre="Hardstyle", bpm="")
    p1_path = tmp_path / "p1.json"
    p1 = run_master_sheet_plan(cfg1, db1, fields="bpm", export_json=p1_path, sheets_override=ro1)
    res1 = run_master_sheet_execute(
        cfg1, db1, plan_path=p1_path, confirm_sha256=p1["plan_sha256"],
        journal_path=tmp_path / "j_corrupt.json", sheets_override=ro1, controlled_sheets_override=ctrl1, show_progress=False,
    )
    assert res1["status"] == "failed"
    assert res1["counts"]["rows_written"] == 0
    assert res1["counts"]["failed"] == 1

    # Case 2: GridData strips userEnteredValue -> raw_type == "unknown" -> CANNOT count as verified!
    cfg2, db2 = _setup_env(tmp_path / "c2")
    api2 = FakeGoogleSheetsV4ApiService()
    ro2, ctrl2 = _wrap_services(api2)
    _seed_track(db2, "FID_UNKNOWN_RB", "UnknownRB.wav", artist="Artist", title="UnknownRB", acoustic_bpm=155.0)
    api2.add_track_row(2, "FID_UNKNOWN_RB", "UnknownRB.wav", genre="Hardstyle", bpm="")
    p2_path = tmp_path / "p2.json"
    p2 = run_master_sheet_plan(cfg2, db2, fields="bpm", export_json=p2_path, sheets_override=ro2)
    # Strip userEnteredValue during execution readback
    api2.strip_user_entered_value = True
    res2 = run_master_sheet_execute(
        cfg2, db2, plan_path=p2_path, confirm_sha256=p2["plan_sha256"],
        journal_path=tmp_path / "j_unknown.json", sheets_override=ro2, controlled_sheets_override=ctrl2, show_progress=False,
    )
    assert res2["status"] == "failed"
    assert res2["counts"]["rows_written"] == 0
    assert res2["counts"]["failed"] == 1


def test_more_than_50_rows_multi_batch_resume_drift_and_legacy_rollback(tmp_path, monkeypatch):
    cfg, db = _setup_env(tmp_path)
    api = FakeGoogleSheetsV4ApiService()
    ro, ctrl = _wrap_services(api)

    for idx in range(55):
        fid = f"FID_BATCH_{idx:03d}"
        _seed_track(db, fid, f"Track_{idx:03d}.wav", artist="Artist", title=f"Track_{idx:03d}", acoustic_bpm=150.0 + (idx % 10))
        api.add_track_row(idx + 2, fid, f"Track_{idx:03d}.wav", genre="Hardstyle", bpm="")

    plan_path = tmp_path / "big_plan.json"
    journal_path = tmp_path / "big_journal.json"
    plan = run_master_sheet_plan(cfg, db, fields="bpm", export_json=plan_path, sheets_override=ro)
    assert plan["row_count"] == 55
    assert plan["metadata_field_writes"] == 55

    # Simulate interruption right before batch 2 + human drift on row 53 before resume
    import musicvault.core.master_sheets as ms_mod

    real_exec = ms_mod.execute_approved_tracks_writes
    calls = {"n": 0}

    def interrupt_second(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise KeyboardInterrupt("interrupted after batch 1")
        return real_exec(*args, **kwargs)

    monkeypatch.setattr(ms_mod, "execute_approved_tracks_writes", interrupt_second)
    with pytest.raises(KeyboardInterrupt):
        run_master_sheet_execute(
            cfg, db, plan_path=plan_path, confirm_sha256=plan["plan_sha256"],
            journal_path=journal_path, sheets_override=ro, controlled_sheets_override=ctrl, show_progress=False,
        )
    assert len(api.wire_writes) == 1
    assert api.uev(2, 4) == {"numberValue": 150}

    # Human edits row 53 BPM cell after batch 1 -> must be drift_held on resume, never overwritten!
    api.set_raw(53, 4, 160)
    monkeypatch.setattr(ms_mod, "execute_approved_tracks_writes", real_exec)
    resumed = run_master_sheet_execute(
        cfg, db, plan_path=plan_path, confirm_sha256=plan["plan_sha256"],
        journal_path=journal_path, sheets_override=ro, controlled_sheets_override=ctrl, show_progress=False,
    )
    assert resumed["counts"]["rows_written"] == 54
    assert resumed["state_counts"].get("drift_held") == 1
    assert api.uev(53, 4) == {"numberValue": 160}  # untouched human edit!
    assert api.uev(56, 4) == {"numberValue": 154}  # batch 2 written as true number!

    # Legacy v2.2.7 string-BPM rollback compatibility (untouched legacy manifest restores string)
    legacy_mid = "sheets_tracks_legacy_227"
    api.set_raw(56, 4, "154")
    db.save_rollback_manifest(
        legacy_mid,
        "applied",
        {
            "manifest_id": legacy_mid,
            "kind": "tracks_approved_write",
            "spreadsheet_id": cfg.sheet_id,
            "preview_sha256": "legacy_sha_227",
            "header_writes": [],
            "row_updates": [
                {
                    "row_num": 56,
                    "file_id": "FID_BATCH_054",
                    "drive_id_col_0": 14,
                    "cell_writes": [
                        {"range": "Tracks!E56", "col_index_0": 4, "before": "153", "after": "154"}
                    ],
                }
            ],
        },
    )
    rb_legacy = rollback_sheets_manifest(cfg, db, ctrl, legacy_mid)
    assert rb_legacy["status"] == "rolled_back"
    assert api.uev(56, 4) == {"stringValue": "153"}


# ---------------------------------------------------------------------------
# Group B: Six Contradiction Fixtures + Independent Field Progression + Locks
# ---------------------------------------------------------------------------


def test_six_contradiction_fixtures_hold_conflicting_fields_and_keep_safe_fields_writable(tmp_path):
    cfg, db = _setup_env(tmp_path, disabled="sonovault")
    api = FakeGoogleSheetsV4ApiService()
    ro, _ctrl = _wrap_services(api)

    # 1. Galway Girl - Martin Jensen Remix (Pop, SonoVault 100 vs Acoustic 200, embedded 100)
    _seed_track(
        db, "FIX_GALWAY", "Galway Girl - Martin Jensen Remix.wav",
        artist="Ed Sheeran, Martin Jensen", title="Galway Girl - Martin Jensen Remix",
        duration=196.06, embedded_bpm="100", acoustic_bpm=200.0, analyzer_version="2.0.7",
        candidates=[
            Candidate(
                provider="SonoVault", source_family="sonovault",
                title="Galway Girl (Martin Jensen Remix)", artists=["Ed Sheeran", "Martin Jensen"],
                duration=196.0, bpm=100.0, genre=["Pop"],
                verification="Duration supported", match_confidence="exact",
                genre_evidence_kind="recording_specific", content_version="v1",
            )
        ],
    )
    api.add_track_row(2, "FIX_GALWAY", "Galway Girl - Martin Jensen Remix.wav", genre="Pop", bpm="")

    # 2. Keep on Moving (Pop / Dance Pop, SonoVault 130 vs Acoustic 128)
    _seed_track(
        db, "FIX_KEEPON", "Keep on Moving.wav",
        artist="Kastuvas & Emie", title="Keep on Moving",
        duration=177.56, embedded_bpm="63.8", acoustic_bpm=128.0, analyzer_version="2.0.7",
        candidates=[
            Candidate(
                provider="SonoVault", source_family="sonovault",
                title="Keep On Moving", artists=["Emie", "Kastuvas"],
                duration=177.0, bpm=130.0, genre=["Dance", "Dance Pop"],
                verification="Duration supported", match_confidence="exact",
                genre_evidence_kind="recording_specific", content_version="v1",
            )
        ],
    )
    api.add_track_row(3, "FIX_KEEPON", "Keep on Moving.wav", genre="Pop", bpm="")

    # 3. Black and Yellow (Hip-Hop, SonoVault 164 vs Acoustic 109)
    _seed_track(
        db, "FIX_BLACKYELLOW", "Black and Yellow.flac",
        artist="Wiz Khalifa", title="Black and Yellow",
        duration=217.67, embedded_bpm="109.1", acoustic_bpm=109.0, analyzer_version="2.0.7",
        candidates=[
            Candidate(
                provider="SonoVault", source_family="sonovault",
                title="Black and Yellow", artists=["Wiz Khalifa"],
                duration=220.0, bpm=164.0, genre=["Hip-Hop/Rap"],
                verification="ISRC supported", match_confidence="exact",
                genre_evidence_kind="recording_specific", content_version="v1",
            )
        ],
    )
    api.add_track_row(4, "FIX_BLACKYELLOW", "Black and Yellow.flac", genre="Hip-Hop", bpm="")

    # 4. I Kinda Like That (Rock, SonoVault 91 vs Acoustic 182, embedded 90.9)
    _seed_track(
        db, "FIX_PARADOX", "I Kinda Like That.flac",
        artist="The Paradox", title="I Kinda Like That",
        duration=159.51, embedded_bpm="90.9", acoustic_bpm=182.0, analyzer_version="2.0.7",
        candidates=[
            Candidate(
                provider="SonoVault", source_family="sonovault",
                title="I Kinda Like That", artists=["The Paradox"],
                duration=160.0, bpm=91.0, genre=["Rock"],
                verification="ISRC supported", match_confidence="exact",
                genre_evidence_kind="recording_specific", content_version="v1",
            )
        ],
    )
    api.add_track_row(5, "FIX_PARADOX", "I Kinda Like That.flac", genre="Rock", bpm="")

    # 5. In Da Club - D-Nasty (Drum & Bass, SonoVault 175 vs Acoustic 117)
    _seed_track(
        db, "FIX_INDACLUB", "In Da Club - D-Nasty.flac",
        artist="D-Nasty", title="In Da Club",
        duration=268.07, acoustic_bpm=117.0, analyzer_version="2.0.7",
        candidates=[
            Candidate(
                provider="SonoVault", source_family="sonovault",
                title="In Da Club", artists=["D-Nasty"],
                duration=268.0, bpm=175.0, genre=["Drum & Bass"],
                verification="ISRC supported", match_confidence="exact",
                genre_evidence_kind="recording_specific", content_version="v1",
            )
        ],
    )
    api.add_track_row(6, "FIX_INDACLUB", "In Da Club - D-Nasty.flac", genre="Drum & Bass", bpm="")

    # 6. 01 Come with Me.wav (Acoustic 155 BPM + 10B key + stale provisional field_decision 10B vs SonoVault 10A)
    _seed_track(
        db, "FIX_COMEWITHME", "01 Come with Me.wav",
        artist="Darren Styles & KYANU", title="Come with Me",
        duration=166.09, acoustic_bpm=155.0, acoustic_key="10B", acoustic_key_conf="MEDIUM",
        analyzer_version="2.2.0",
        candidates=[
            Candidate(
                provider="SonoVault", source_family="sonovault",
                title="Come with Me", artists=["KYANU", "Darren Styles"],
                duration=191.0, bpm=155.0, key="10A", genre=["Hardcore"],
                verification="Duration conflict", match_confidence="text_only",
                content_version="v1",
            )
        ],
    )
    _seed_decision(
        db, "FIX_COMEWITHME", "key", "10B",
        level="MEDIUM", state="MEDIUM_PROVISIONAL",
        reason="key_only_recovery:provider:Local Acoustic DSP",
    )
    api.add_track_row(7, "FIX_COMEWITHME", "01 Come with Me.wav", genre="Hardstyle", bpm="", key="")

    # 7. Positive control: legitimate uptempo DJ 2x octave corroboration (Hardcore 100 vs 200) -> WRITABLE 200!
    _seed_track(
        db, "FIX_OCTAVE_OK", "Headbanger.wav",
        artist="Bionator Project", title="Headbanger",
        duration=200.0, acoustic_bpm=200.0, analyzer_version="2.0.7",
        candidates=[
            Candidate(
                provider="SonoVault", source_family="sonovault",
                title="Headbanger", artists=["Bionator Project"],
                duration=200.0, bpm=100.0, genre=["Hardcore"],
                verification="Duration supported", match_confidence="exact",
                genre_evidence_kind="recording_specific", content_version="v1",
            )
        ],
    )
    api.add_track_row(8, "FIX_OCTAVE_OK", "Headbanger.wav", genre="Hardcore", bpm="")

    # 8. Positive control: clean MEDIUM BPM + verified standalone acoustic key -> BOTH writable!
    _seed_track(
        db, "FIX_CLEAN", "CleanTrack.wav",
        artist="CleanArtist", title="CleanTrack",
        duration=200.0, acoustic_bpm=152.0, acoustic_key="9A", acoustic_key_conf="MEDIUM",
        analyzer_version="2.2.0",
    )
    api.add_track_row(9, "FIX_CLEAN", "CleanTrack.wav", genre="Hardstyle", bpm="", key="")

    plan = run_master_sheet_plan(cfg, db, fields="all", sheets_override=ro)
    by_id = {
        r["file_id"]: {fc["field"]: fc for fc in r["field_changes"]}
        for r in plan["rows"]
    }
    held_by_pair = {
        (h["file_id"], h["field"]): h
        for h in plan["authority_held"]
    }

    # All 5 BPM contradictions MUST be held!
    for bpm_fid in ("FIX_GALWAY", "FIX_KEEPON", "FIX_BLACKYELLOW", "FIX_PARADOX", "FIX_INDACLUB"):
        assert "bpm" not in by_id.get(bpm_fid, {}), f"{bpm_fid} BPM contradiction must be held"
        assert held_by_pair[(bpm_fid, "bpm")]["code"] == HOLD_TEMPO_CONFLICT

    # Key contradiction on Come with Me MUST be held, while BPM=155 remains writable as typed int!
    assert "key" not in by_id.get("FIX_COMEWITHME", {})
    assert held_by_pair[("FIX_COMEWITHME", "key")]["code"] == HOLD_KEY_RECOVERY_CONFLICT
    assert by_id["FIX_COMEWITHME"]["bpm"]["after"] == "155"
    assert by_id["FIX_COMEWITHME"]["bpm"]["value_type"] == "number"

    # Positive controls remain writable with typed contract
    assert by_id["FIX_OCTAVE_OK"]["bpm"]["after"] == "200"
    assert by_id["FIX_OCTAVE_OK"]["bpm"]["value_type"] == "number"
    assert by_id["FIX_CLEAN"]["bpm"]["after"] == "152"
    assert by_id["FIX_CLEAN"]["bpm"]["value_type"] == "number"
    assert by_id["FIX_CLEAN"]["key"]["after"] == "9A"
    assert by_id["FIX_CLEAN"]["key"]["value_type"] == "string"

    # Verify the library_authority / sheet_live path enforces the EXACT same holds!
    snap = read_sheet_snapshot(ro, cfg.sheet_id)
    auth_bundle = load_authority_records(db, cfg, scope="all")
    live_plan = build_live_field_plan(snap, auth_bundle["tracks"])
    live_by_id = {
        r["file_id"]: {fc["field"]: fc for fc in r["field_changes"]}
        for r in live_plan["write_rows"]
    }
    for bpm_fid in ("FIX_GALWAY", "FIX_KEEPON", "FIX_BLACKYELLOW", "FIX_PARADOX", "FIX_INDACLUB"):
        assert "bpm" not in live_by_id.get(bpm_fid, {})
    assert "key" not in live_by_id.get("FIX_COMEWITHME", {})
    assert live_by_id["FIX_COMEWITHME"]["bpm"]["after"] == "155"


def test_user_lock_empty_display_formula_and_hardstyle_under_150_guards(tmp_path):
    cfg, db = _setup_env(tmp_path)
    api = FakeGoogleSheetsV4ApiService()
    ro, ctrl = _wrap_services(api)

    # 1. Explicit manual user lock on Key stays protected even when conflicting evidence exists
    _seed_track(
        db, "FID_USER_LOCK", "UserLock.wav",
        artist="Artist", title="UserLock",
        acoustic_bpm=155.0, acoustic_key="10B", acoustic_key_conf="MEDIUM",
        candidates=[
            Candidate(
                provider="SonoVault", source_family="sonovault",
                title="UserLock", artists=["Artist"],
                duration=200.0, key="10A",
                verification="Duration supported", match_confidence="exact", content_version="v1",
            )
        ],
    )
    db.set_manual_field_lock("FID_USER_LOCK", "key", "10A", source="manual")
    api.add_track_row(2, "FID_USER_LOCK", "UserLock.wav", genre="Hardstyle", bpm="", key="10A")

    # 2. Empty-display formula (=IF(A3="","",150) rendering as "") must NEVER be overwritten!
    _seed_track(db, "FID_EMPTY_FORMULA", "EmptyFormula.wav", artist="Artist", title="EmptyFormula", acoustic_bpm=155.0)
    api.add_track_row(3, "FID_EMPTY_FORMULA", "EmptyFormula.wav", genre="Hardstyle", bpm="")
    api.set_cell_struct(
        3, 4,
        user_entered={"formulaValue": '=IF(A3="","",150)'},
        effective={"stringValue": ""},
        formatted="",
    )

    # 3. Hardstyle under 150 BPM (78 BPM acoustic, no corroboration) held for review — never blindly doubled!
    _seed_track(db, "FID_HS_SLOW", "SlowHardstyle.wav", artist="Artist", title="SlowHardstyle", acoustic_bpm=78.0)
    api.add_track_row(4, "FID_HS_SLOW", "SlowHardstyle.wav", genre="Hardstyle", bpm="")

    plan = run_master_sheet_plan(cfg, db, fields="all", sheets_override=ro)
    by_id = {r["file_id"]: {fc["field"]: fc for fc in r["field_changes"]} for r in plan["rows"]}

    # User-locked key untouched; independent BPM=155 still writable
    assert "key" not in by_id.get("FID_USER_LOCK", {})
    assert by_id["FID_USER_LOCK"]["bpm"]["after"] == "155"
    assert by_id["FID_USER_LOCK"]["bpm"]["value_type"] == "number"

    # Empty-display formula never proposed
    assert "bpm" not in by_id.get("FID_EMPTY_FORMULA", {})

    # Hardstyle 78 BPM never blindly doubled to 156
    hs_bpm = by_id.get("FID_HS_SLOW", {}).get("bpm")
    assert hs_bpm is None or hs_bpm["after"] != "156"

    # Direct preflight refusal if an approved plan targets an empty-display formula cell
    p_path = tmp_path / "p_lock.json"
    p_lock = run_master_sheet_plan(cfg, db, fields="bpm", file_ids=["FID_USER_LOCK"], export_json=p_path, sheets_override=ro)
    # Turn E2 into an empty-display formula after planning -> preflight MUST refuse!
    api.set_cell_struct(
        2, 4,
        user_entered={"formulaValue": '=IF(A2="","",155)'},
        effective={"stringValue": ""},
        formatted="",
    )
    res = run_master_sheet_execute(
        cfg, db, plan_path=p_path, confirm_sha256=p_lock["plan_sha256"],
        journal_path=tmp_path / "j_formula.json", sheets_override=ro, controlled_sheets_override=ctrl, show_progress=False,
    )
    assert res["counts"]["rows_written"] == 0
    assert api.uev(2, 4) == {"formulaValue": '=IF(A2="","",155)'}


# ---------------------------------------------------------------------------
# Group C: P1 Subgenre Parity, Exact-ID Reconciliation, Plan Deltas & CLI Smoke
# ---------------------------------------------------------------------------


def test_subgenre_no_material_conflict_classified_accepted_and_reconciliation_parity(tmp_path):
    # Direct unit test of _classify for HDRR preferred subgenre acceptance vs genuine conflict
    accepted_hdrr = _classify(
        "subgenre",
        {
            "value": "Rawstyle",
            "confidence": "MEDIUM",
            "state": "resolved",
            "reason": "HDRR preferred subgenre policy: exact track page, artist-derived classification, parent Hardstyle accepted, no material conflict",
        },
        locked=False,
    )
    assert accepted_hdrr["category"] == CATEGORY_ACCEPTED
    assert accepted_hdrr["write_ready"] is True

    genuine_conflict = _classify(
        "subgenre",
        {
            "value": "Conflict",
            "confidence": "LOW",
            "state": "conflict",
            "reason": "conflicting evidence",
        },
        locked=False,
    )
    assert genuine_conflict["category"] == CATEGORY_CONFLICT
    assert genuine_conflict["write_ready"] is False

    # End-to-end reconciliation & delta comparison
    cfg, db = _setup_env(tmp_path)
    api = FakeGoogleSheetsV4ApiService()
    ro, _ctrl = _wrap_services(api)
    _seed_track(db, "FID_R1", "R1.wav", artist="Artist", title="R1", acoustic_bpm=155.0, acoustic_key="8A", acoustic_key_conf="MEDIUM")
    api.add_track_row(2, "FID_R1", "R1.wav", genre="Hardstyle", bpm="", key="")

    meta = build_metadata_reconciliation(db, cfg, scope="all")
    plan = run_master_sheet_plan(cfg, db, fields="all", sheets_override=ro)
    recon = build_sheet_authority_reconciliation(db, cfg, sheet_plan=plan, metadata_report=meta)

    assert recon["read_only"] is True
    assert recon["network_requests"] == 0 and recon["db_mutations"] == 0
    assert recon["fields"]["bpm"]["newly_written_proposal"] == 1
    assert recon["fields"]["bpm"]["actual_execution"] == 0
    assert recon["sheet_plan"]["metadata_field_writes"] == 2
    assert recon["sheet_plan"]["type_only_repair_writes"] == 0
    assert recon["sheet_plan"]["review_cell_writes"] > 0

    # Compare against an untyped v1 copy
    old_v1 = json.loads(json.dumps(plan))
    old_v1["plan_version"] = 1
    for r in old_v1["rows"]:
        for fc in r["field_changes"]:
            fc.pop("value_type", None)
    delta = compare_sheet_plans(old_v1, plan)
    assert delta["unchanged_value_type_upgraded"] == 2
    assert delta["added"] == [] and delta["removed"] == []


def test_cli_version_help_and_scoped_file_id_option(tmp_path):
    ver = subprocess.run(
        [sys.executable, "-m", "musicvault", "--version"],
        capture_output=True, text=True, check=False,
    )
    assert ver.returncode == 0
    assert "2.2.8.1" in ver.stdout

    hlp = subprocess.run(
        [sys.executable, "-m", "musicvault", "master-sheets-plan", "--help"],
        capture_output=True, text=True, check=False,
    )
    assert hlp.returncode == 0
    assert "--file-id" in hlp.stdout

    # Scoped --file-id subset test through run_master_sheet_plan
    cfg, db = _setup_env(tmp_path)
    api = FakeGoogleSheetsV4ApiService()
    ro, _ctrl = _wrap_services(api)
    _seed_track(db, "FID_SUB_1", "Sub1.wav", artist="Artist", title="Sub1", acoustic_bpm=150.0)
    _seed_track(db, "FID_SUB_2", "Sub2.wav", artist="Artist", title="Sub2", acoustic_bpm=155.0)
    api.add_track_row(2, "FID_SUB_1", "Sub1.wav", genre="Hardstyle", bpm="")
    api.add_track_row(3, "FID_SUB_2", "Sub2.wav", genre="Hardstyle", bpm="")

    scoped = run_master_sheet_plan(cfg, db, fields="bpm", file_ids=["FID_SUB_1"], sheets_override=ro)
    assert [r["file_id"] for r in scoped["rows"]] == ["FID_SUB_1"]
    assert scoped["selected_file_ids"] == ["FID_SUB_1"]
