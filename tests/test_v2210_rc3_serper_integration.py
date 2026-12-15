"""Offline integration checks for the v2.2.10 Serper delta on the RC3 sheet-authority tree.

These tests do not call Serper, Google, Drive or the live Sheet. They verify that Serper
evidence uses the existing RC3 typed-BPM/field-contract path, that the terms gate and manual
locks still win, and that the disabled feature cannot change normal research.
"""
from __future__ import annotations

from pathlib import Path

from musicvault.cli.serper import run_serper_status
from musicvault.cli.v223 import run_master_sheet_plan
from musicvault.core.serper_workflow import serper_candidates_for_track
from musicvault.models import Candidate

from tests.test_v2281_typed_bpm_repair_preflight_hotfix import FakeGoogleSheetsV4ApiService
from tests.test_v229_sheet_authority_repair import _seed_track, _setup_env, _wrap_services


def _serper_candidate(*, bpm: float = 170.0, key: str = "9A") -> Candidate:
    return Candidate(
        provider="Serper",
        source_family="tunebat",
        title="Saving Light (Hixxy Remix)",
        artists=["Gareth Emery"],
        duration=210.0,
        bpm=bpm,
        key=key,
        verification="Exact title/artist match",
        match_confidence="exact",
        content_version="v1",
        source_metadata={
            "evidence_origin": "serper_google_search",
            "serper_transport": "serper",
            "underlying_source_family": "tunebat",
            "underlying_domain": "tunebat.com",
            "evidence_url": "https://tunebat.com/Info/saving-light-hixxy-remix",
        },
    )


def _seed_serper_track(db, fid: str = "FID_SERPER_RC3") -> None:
    _seed_track(
        db,
        fid,
        "Gareth Emery - Saving Light (Hixxy Remix).flac",
        artist="Gareth Emery",
        title="Saving Light (Hixxy Remix)",
        duration=210.0,
        candidates=[_serper_candidate()],
    )


def test_serper_terms_gate_holds_then_typed_bpm_and_key_use_rc3_contract(tmp_path: Path) -> None:
    cfg, db = _setup_env(tmp_path)
    _seed_serper_track(db)
    api = FakeGoogleSheetsV4ApiService()
    ro, _ctrl = _wrap_services(api)
    api.add_track_row(2, "FID_SERPER_RC3", "Gareth Emery - Saving Light (Hixxy Remix).flac", genre="Hardstyle", bpm="", key="")

    cfg.set("SERPER_TERMS_CLEARED", "False")
    held_plan = run_master_sheet_plan(cfg, db, fields="all", sheets_override=ro)
    assert not any(row["file_id"] == "FID_SERPER_RC3" for row in held_plan["rows"])
    assert held_plan["holds"]["terms_held_candidates"]
    assert held_plan["outcomes"]["field_outcomes"]["bpm"]["blocked"].get("provider_terms_not_cleared") == 1
    assert held_plan["outcomes"]["field_outcomes"]["key"]["blocked"].get("provider_terms_not_cleared") == 1

    cfg.set("SERPER_TERMS_CLEARED", "True")
    plan = run_master_sheet_plan(cfg, db, fields="all", sheets_override=ro)
    row = next(row for row in plan["rows"] if row["file_id"] == "FID_SERPER_RC3")
    changes = {change["field"]: change for change in row["field_changes"]}
    assert changes["bpm"]["after"] == "170"
    assert changes["bpm"]["value_type"] == "number"
    assert changes["key"]["after"] == "9A"
    assert changes["key"]["value_type"] == "string"


def test_manual_key_lock_wins_but_independent_serper_bpm_remains_writable(tmp_path: Path) -> None:
    cfg, db = _setup_env(tmp_path)
    cfg.set("SERPER_TERMS_CLEARED", "True")
    _seed_serper_track(db)
    db.set_manual_field_lock("FID_SERPER_RC3", "key", "1A", source="manual")
    api = FakeGoogleSheetsV4ApiService()
    ro, _ctrl = _wrap_services(api)
    api.add_track_row(2, "FID_SERPER_RC3", "Gareth Emery - Saving Light (Hixxy Remix).flac", genre="Hardstyle", bpm="", key="1A")

    plan = run_master_sheet_plan(cfg, db, fields="all", sheets_override=ro)
    row = next(row for row in plan["rows"] if row["file_id"] == "FID_SERPER_RC3")
    changes = {change["field"]: change for change in row["field_changes"]}
    assert "key" not in changes
    assert changes["bpm"]["after"] == "170"
    assert changes["bpm"]["value_type"] == "number"


def test_status_keeps_configured_export_root_when_it_is_not_created_yet(tmp_path: Path, capsys) -> None:
    cfg, _db = _setup_env(tmp_path)
    configured = tmp_path / "not_created_exports"
    cfg.set("EXPORT_DIR", str(configured))
    result = run_serper_status(cfg)
    capsys.readouterr()
    assert result["ledger_directory"] == str(configured / "serper_metadata_ledger")
    assert result["cache_entries"] == 0


def test_disabled_serper_does_not_change_normal_research(tmp_path: Path) -> None:
    cfg, db = _setup_env(tmp_path)
    cfg.set("SERPER_ENABLED", "False")
    _seed_serper_track(db)
    track = db.get_track("FID_SERPER_RC3")
    assert track is not None
    candidates, audit = serper_candidates_for_track(cfg, db, track)
    assert candidates == []
    assert audit["status"] == "skipped"
    assert audit["reason"] == "serper_disabled"
    assert audit["queries"] == 0
