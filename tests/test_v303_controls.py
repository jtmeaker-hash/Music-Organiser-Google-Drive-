"""Isolated tests for V3.0.3.1 guarded production controls (no live providers)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from musicvault.v3.config import V3Config
from musicvault.v3.duplicate_control import build_duplicate_review, duplicate_review_csv_rows
from musicvault.v3.migrate import migrate_legacy
from musicvault.v3.organise import (
    OrganisationHold,
    SimulatedDriveTransport,
    execute_organisation,
    persist_plan,
    plan_organisation,
)
from musicvault.v3.recovery_control import (
    EXECUTION_CONFIRM_PHRASE,
    RecoveryHold,
    build_recovery_plan,
    execute_recovery_plan,
)
from musicvault.v3.schema import V3Database, set_field_decision
from musicvault.v3.sheet_control import (
    MAX_SHEET_ROWS_PER_RUN,
    SHEET_SYNC_CONFIRM_PHRASE,
    SheetControlHold,
    preview_sheet_exact,
    preview_subgenre_dropdowns,
    sync_sheet_exact,
)
from musicvault.v3.sheet_v2 import (
    KEY_TO_COL,
    TAB_TRACKS,
    TITLE,
    FakeSheetTransport,
    SheetV2Error,
    ensure_sheet_v2,
)
from v3_helpers import LEGACY_SHEET_ID, make_legacy_db


def _migrated(tmp_path: Path):
    legacy = make_legacy_db(tmp_path / "legacy.db")
    target = tmp_path / "v3.db"
    cfg = V3Config(tmp_path / "cfg", db_path=target)
    migrate_legacy(legacy, target, archive_dir=tmp_path / "archive", config=cfg)
    return V3Database(target, initialize=False), cfg, target


def test_recovery_plan_and_exact_execution_journals_readback_and_guards(tmp_path):
    db, _cfg, _target = _migrated(tmp_path)
    # Simulate a stale decision that the existing resolver can legitimately improve.
    with db.writer() as c:
        set_field_decision(c, "f6", "genre", "", "missing", "", "stale_pre_policy", [], actor="fixture")
        set_field_decision(c, "f5", "bpm", "", "missing", "", "stale_locked_fixture", [], actor="fixture")
        set_field_decision(c, "f2", "bpm", "0", "candidate", "LOW", "stale_duplicate_fixture", [], actor="fixture")
    plan = build_recovery_plan(db)
    assert plan["mode"] == "read_only_preview_no_mutation" and plan["auto_action"] == "none_no_metadata_recovery_write"
    eligible_ids = [e["file_id"] for e in plan["eligible_rows"]]
    assert "f6" in eligible_ids
    # Manual-locked f5 and duplicate-linked f2/f3 stay held, never eligible.
    assert "f5" not in eligible_ids and "f2" not in eligible_ids
    assert plan["held_excluded_counts"].get("manual_locked_field", 0) >= 1
    assert plan["held_excluded_counts"].get("duplicate_or_unresolved_identity", 0) >= 1
    digest = plan["eligible_digest"]
    assert digest == plan["plan_digest"] and len(digest) == 64
    f6_changes = [c for e in plan["eligible_rows"] if e["file_id"] == "f6" for c in e["changes"]]
    assert any(c["field"] == "genre" and c["preview"]["value"] == "Hardstyle" and c["preview"]["state"] in ("accepted", "verified") for c in f6_changes)

    with pytest.raises(RecoveryHold, match="explicit_confirmation"):
        execute_recovery_plan(db, digest, ["f6"], confirm=False, max_files=10)
    with pytest.raises(RecoveryHold, match="plan_digest_mismatch"):
        execute_recovery_plan(db, "0" * 64, ["f6"], confirm=True, max_files=10)
    with pytest.raises(RecoveryHold, match="not_in_eligible_plan"):
        execute_recovery_plan(db, digest, ["f5"], confirm=True, max_files=10)
    with pytest.raises(RecoveryHold, match="plan_digest_mismatch"):
        execute_recovery_plan(db, digest, ["f6"], confirm=True, max_files=10, exclude_ids=["f6"])

    res = execute_recovery_plan(db, digest, ["f6"], confirm=True, max_files=10)
    assert res["status"] == "completed" and res["changed_files"] == 1 and res["changed_fields"] == 1
    assert res["readback_verified"] is True
    assert [r["file_id"] for r in res["changed_rows"]] == ["f6"]
    assert res["changed_rows"][0]["changes"][0]["field"] == "genre"
    assert res["changed_rows"][0]["changes"][0]["after"]["value"] == "Hardstyle"
    with db.reader() as c:
        dec = c.execute("SELECT value,state,confidence FROM field_decisions WHERE file_id='f6' AND field_name='genre'").fetchone()
        assert dec["value"] == "Hardstyle" and dec["state"] in ("accepted", "verified")
        job = c.execute("SELECT status,processed,succeeded FROM jobs WHERE job_id=?", (res["job_id"],)).fetchone()
        assert job["status"] == "completed" and job["processed"] == 1 and job["succeeded"] == 1
        assert c.execute("SELECT COUNT(*) FROM operation_journal WHERE job_id=? AND operation='metadata_recovery' AND status='verified'", (res["job_id"],)).fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM job_checkpoints WHERE job_id=?", (res["job_id"],)).fetchone()[0] >= 2
        manifest = c.execute("SELECT status FROM rollback_manifests WHERE manifest_id=?", (res["rollback_manifest_id"],)).fetchone()
        assert manifest and manifest["status"] == "applied"
        hist = c.execute("SELECT COUNT(*) FROM decision_history WHERE file_id='f6' AND field_name='genre' AND actor='owner'").fetchone()[0]
        assert hist == 1
    # Idempotent second plan no longer proposes f6.
    again = build_recovery_plan(db)
    assert "f6" not in [e["file_id"] for e in again["eligible_rows"]]
    # Excluded completed ID checkpoint removes it from the plan before execution.
    excl = build_recovery_plan(db, exclude_ids=["f6"])
    assert excl["excluded_completed_ids_count"] == 1


def test_sheet_exact_preview_sync_digest_scope_readback_and_no_retry(tmp_path):
    db, cfg, _target = _migrated(tmp_path)
    tr = FakeSheetTransport()
    sid = ensure_sheet_v2(db, cfg, tr, title=TITLE)["spreadsheet_id"]
    grid = tr.spreadsheets[sid]["tabs"][TAB_TRACKS]
    row_f6 = next(r for r in grid if str(r[0]) == "f6")
    row_f2 = next(r for r in grid if str(r[0] if r else "") == "f2")
    row_f6[KEY_TO_COL["status"]] = "stale_status_cell"
    row_f2[KEY_TO_COL["status"]] = "out_of_scope_stale"
    with db.reader() as c:
        outbox_before = c.execute("SELECT COUNT(*) FROM sync_outbox").fetchone()[0]

    pv = preview_sheet_exact(db, tr, sid, ["f6"], legacy_sheet_id=LEGACY_SHEET_ID)
    assert pv["mode"] == "read_only_preview_no_mutation" and pv["auto_action"] == "none_no_sheet_write"
    assert pv["rows_with_changes"] == ["f6"] and pv["cell_count"] == 1
    assert pv["cells"][0]["key"] == "status" and pv["cells"][0]["expected_before"] == "stale_status_cell"
    assert pv["blocked"] is False
    digest = pv["plan_digest"]
    with db.reader() as c:
        assert c.execute("SELECT COUNT(*) FROM sync_outbox").fetchone()[0] == outbox_before

    with pytest.raises(SheetControlHold, match="explicit_confirmation"):
        sync_sheet_exact(db, tr, sid, digest, ["f6"], confirm=False, legacy_sheet_id=LEGACY_SHEET_ID)
    with pytest.raises(SheetControlHold, match="plan_digest_mismatch"):
        sync_sheet_exact(db, tr, sid, "0" * 64, ["f6"], confirm=True, legacy_sheet_id=LEGACY_SHEET_ID)
    with pytest.raises(SheetControlHold, match="exact_file_ids_exceed_sheet_cap"):
        preview_sheet_exact(db, tr, sid, [f"id{i}" for i in range(MAX_SHEET_ROWS_PER_RUN + 1)])
    with pytest.raises(SheetControlHold, match="exact_file_ids_duplicate"):
        preview_sheet_exact(db, tr, sid, ["f6", "f6"])
    with pytest.raises(Exception):
        preview_sheet_exact(db, tr, LEGACY_SHEET_ID, ["f6"], legacy_sheet_id=LEGACY_SHEET_ID)
    with pytest.raises(SheetV2Error, match="legacy Sheet ID"):
        sync_sheet_exact(db, tr, LEGACY_SHEET_ID, digest, ["f6"], confirm=True, legacy_sheet_id=LEGACY_SHEET_ID)

    res = sync_sheet_exact(db, tr, sid, digest, ["f6"], confirm=True, legacy_sheet_id=LEGACY_SHEET_ID)
    assert res["ok"] is True and res["status"] == "verified"
    assert res["rows_changed"] == ["f6"] and res["rows_changed_count"] == 1
    assert res["applied_cells_count"] == 1
    with db.reader() as c:
        want_status = c.execute(
            "SELECT value FROM field_decisions WHERE file_id='f6' AND field_name='status'"
        ).fetchone()
    # Projection status is computed; the cell must no longer be the stale text.
    assert row_f6[KEY_TO_COL["status"]] != "stale_status_cell"
    assert row_f2[KEY_TO_COL["status"]] == "out_of_scope_stale"
    with db.reader() as c:
        assert c.execute("SELECT COUNT(*) FROM sync_outbox WHERE file_id='f2'").fetchone()[0] == 0
        applied = c.execute("SELECT COUNT(*) FROM sync_outbox WHERE file_id='f6' AND field_name='status' AND status='applied'").fetchone()[0]
        assert applied == 1
        assert c.execute("SELECT COUNT(*) FROM sheet_edit_journal WHERE row_file_id='f6' AND column_name='status' AND result='applied'").fetchone()[0] >= 1

    # Exact row now matches projection: fresh preview is a no-op with a new digest.
    pv2 = preview_sheet_exact(db, tr, sid, ["f6"], legacy_sheet_id=LEGACY_SHEET_ID)
    assert pv2["cell_count"] == 0 and pv2["blocked"] is False
    res2 = sync_sheet_exact(db, tr, sid, pv2["plan_digest"], ["f6"], confirm=True, legacy_sheet_id=LEGACY_SHEET_ID)
    assert res2["status"] == "no_op" and res2["ok"] is True and res2["rows_changed_count"] == 0
    # Out-of-scope stale f2 still untouched and no outbox row created for it.
    assert row_f2[KEY_TO_COL["status"]] == "out_of_scope_stale"

    # A pending exact-ID outbox row with in-flight/ambiguous state must block automatic retry.
    with db.writer() as c:
        c.execute(
            "INSERT INTO sync_outbox(target_spreadsheet_id, tab_name, file_id, field_name, value_json, value_type, "
            "expected_before_json, expected_revision, status, attempts, idempotency_key, created_utc, updated_utc) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sid, TAB_TRACKS, "f6", "status", json.dumps("x"), "string", json.dumps("y"), 1, "in_flight", 1,
             "test-inflight-key", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
        )
    with pytest.raises(SheetControlHold, match="sheet_plan_blocked"):
        sync_sheet_exact(db, tr, sid, pv2["plan_digest"], ["f6"], confirm=True, legacy_sheet_id=LEGACY_SHEET_ID)
    with db.writer() as c:
        c.execute("DELETE FROM sync_outbox WHERE idempotency_key='test-inflight-key'")

    # Title/artist drift is blocked by this scoped path.
    row_f6[KEY_TO_COL["artist"]] = "stale artist text"
    pv3 = preview_sheet_exact(db, tr, sid, ["f6"], legacy_sheet_id=LEGACY_SHEET_ID)
    assert any("protected_track_text_change_requires_separate_review" in r for r in pv3["blocked_reasons"])


def test_sheet_subgenre_dropdown_preview_is_read_only(tmp_path):
    db, cfg, _target = _migrated(tmp_path)
    tr = FakeSheetTransport()
    sid = ensure_sheet_v2(db, cfg, tr, title=TITLE)["spreadsheet_id"]
    before_updates = len(tr.value_updates)
    before_batch = len(tr.batch_updates)
    pv = preview_subgenre_dropdowns(tr, sid, legacy_sheet_id=LEGACY_SHEET_ID)
    assert pv["mode"] == "read_only_preview_no_mutation" and pv["auto_action"] == "none_no_dropdown_write"
    assert pv["user_defined_optional_not_a_gate"] is True and pv["sync_supported"] is False
    assert pv["desired_parent_count"] >= 20 and pv["desired_subgenre_option_count"] > 30
    assert "Hardstyle" in pv["desired_by_parent"] and "Rawstyle" in pv["desired_by_parent"]["Hardstyle"]
    assert len(tr.value_updates) == before_updates and len(tr.batch_updates) == before_batch


def test_parent_routing_canary_opt_in_folder_creation_and_cap_5(tmp_path):
    db, _cfg, _target = _migrated(tmp_path)
    plan = plan_organisation(db, vault_root_id="vault-root", source_root_id="src-root", include_verified=True)
    persist_plan(db, plan)
    planned = sorted([i for i in plan["items"] if i["status"] == "planned" and not i["blockers"]], key=lambda i: i["file_id"])
    assert planned
    item = planned[0]
    digest = plan["plan_digest"]

    # Opt-in path creates only the needed canonical destination folder and moves by exact ID.
    tr = SimulatedDriveTransport(vault_root_id="vault-root", source_root_id="src-root")
    tr.add_folder("src-parent", "Src", "src-root")
    tr.add_file(item["file_id"], item.get("file_name") or "x.flac", "src-parent")
    with pytest.raises(OrganisationHold, match="canary_cap_exceeded:max_5"):
        execute_organisation(db, digest, transport=tr, vault_root_id="vault-root", source_root_id="src-root",
                             confirm=True, canary_file_ids=["a", "b", "c", "d", "e", "f"], max_canary_moves=5)
    res = execute_organisation(
        db, digest, transport=tr, vault_root_id="vault-root", source_root_id="src-root", confirm=True,
        canary_file_ids=[item["file_id"]], max_canary_moves=5, allow_canary_folder_creation=True,
    )
    assert res["status"] == "completed" and res["moved"] == 1
    assert res["allow_canary_folder_creation"] is True and res["canary_cap"] == 5
    ops = [c["op"] for c in tr.calls if c["op"] in ("create_folder", "move_file")]
    assert ops[-1] == "move_file" and ops.count("create_folder") >= 1
    assert any(f["created"] for f in res["folder_creations"])
    with db.reader() as c:
        journals = [dict(r) for r in c.execute("SELECT operation,status FROM operation_journal WHERE file_id=? OR operation='create_folder'", (item["file_id"],)).fetchall()]
        assert any(j["operation"] == "create_folder" and j["status"] == "created" for j in journals)
        assert any(j["operation"] == "move_file" and j["status"] == "verified" for j in journals)

    # Without opt-in, missing destination folder is refused with no movement.
    (tmp_path / "second").mkdir()
    db2, _cfg2, _target2 = _migrated(tmp_path / "second")
    plan2 = plan_organisation(db2, vault_root_id="vault-root", source_root_id="src-root", include_verified=True)
    item2 = sorted([i for i in plan2["items"] if i["status"] == "planned" and not i["blockers"]], key=lambda i: i["file_id"])[0]
    tr2 = SimulatedDriveTransport(vault_root_id="vault-root", source_root_id="src-root")
    tr2.add_folder("src-parent", "Src", "src-root")
    tr2.add_file(item2["file_id"], item2.get("file_name") or "x.flac", "src-parent")
    with pytest.raises(OrganisationHold, match="canary_stopped"):
        execute_organisation(db2, plan2["plan_digest"], transport=tr2, vault_root_id="vault-root", source_root_id="src-root",
                             confirm=True, canary_file_ids=[item2["file_id"]], max_canary_moves=5, allow_canary_folder_creation=False)
    assert not [c for c in tr2.calls if c["op"] in ("move_file", "create_folder")]


def test_duplicate_review_compact_from_cached_evidence_has_no_mutation_policy(tmp_path):
    detailed = {
        "schema": "test_isrc_detailed", "generated_utc": "2026-12-19T00:00:00Z",
        "mode": "read_only", "auto_action": "none", "production_mutation": False,
        "scope_counts": {"active_files": 2, "incoming_files": 1, "all_incoming_flac": True,
                         "incoming_unique_ids": 1, "incoming_unique_md5": 1,
                         "incoming_total_size_bytes": 100, "incoming_ids_already_in_active_db": 0},
        "isrc_coverage": {"active": {"files_total": 2, "files_with_trusted_isrc": 1, "files_with_trusted_embedded_isrc": 1,
                                     "files_with_trusted_catalogue_isrc": 0, "availability_counts": {"trusted_valid_embedded_tag": 1}},
                          "incoming": {"files_total": 1, "files_with_trusted_isrc": 0,
                                       "files_isrc_not_captured_unknown": 1, "availability_counts": {"unknown_not_captured_in_existing_evidence": 1}}},
        "pair_summary": {
            "incoming_cross_md5_comparisons": 2, "incoming_cross_exact_md5_matches": 0,
            "incoming_intra_md5_comparisons": 0, "incoming_intra_exact_md5_matches": 0,
            "incoming_active_live_metadata_pairs": 1, "incoming_intra_live_metadata_pairs": 0,
            "incoming_metadata_live_equals_prior_status_counts": True,
            "active_isrc_index_strong_trusted_candidates": 1, "unique_pair_dedup_key": "sorted ids",
        },
        "provider_attempts_and_limits": {"network_attempts": 0, "audio_downloads": 0, "bytes_downloaded": 0,
                                          "pcm_comparisons_run": 0, "pcm_status": "NOT_RUN"},
        "limitations": ["incoming ISRC not captured"],
        "per_file_coverage": [
            {"file_id": "inc1", "cohort": "incoming", "file_name": "A.wav", "artist": "A", "title": "T",
             "md5": "md5-inc", "size": 100, "parent_id": "", "path": "Electric Fox/A.wav",
             "observed_path": "Electric Fox/A.wav", "isrc_availability": "unknown_not_captured_in_existing_evidence",
             "trusted_isrcs": [], "isrc_not_captured": True},
            {"file_id": "act1", "cohort": "active", "file_name": "A.wav", "artist": "A", "title": "T",
             "md5": "md5-a", "size": 100, "root_role": "source", "isrc_availability": "trusted_valid_embedded_tag",
             "trusted_isrcs": ["USABC1234567"], "embedded_isrc_raw": "USABC1234567"},
            {"file_id": "act2", "cohort": "active", "file_name": "A copy.wav", "artist": "A", "title": "T",
             "md5": "md5-a", "size": 100, "root_role": "vault", "isrc_availability": "trusted_valid_embedded_tag",
             "trusted_isrcs": ["USABC1234567"], "embedded_isrc_raw": "USABC1234567"},
        ],
        "active_isrc_pairs": [{
            "file_a": {"file_id": "act1", "file_name": "A.wav", "md5": "md5-a", "size": 100},
            "file_b": {"file_id": "act2", "file_name": "A copy.wav", "md5": "md5-a", "size": 100},
            "status": "EXACT_MD5_BYTE_DUPLICATE", "confidence": "HIGH", "reason": "exact_md5_byte_identity",
            "category": "active_exact_md5_group_pair", "evidence_class": "confirmed_byte_duplicate",
            "hold_reasons": [], "review_required": False,
        }],
        "active_ambiguous_isrc_pairs": [], "active_exact_md5_pairs": [{
            "file_a": {"file_id": "act1", "file_name": "A.wav", "md5": "md5-a", "size": 100, "root_role": "source"},
            "file_b": {"file_id": "act2", "file_name": "A copy.wav", "md5": "md5-a", "size": 100, "root_role": "vault"},
            "status": "EXACT_MD5_BYTE_DUPLICATE", "confidence": "HIGH", "reason": "exact_md5_byte_identity",
            "category": "active_exact_md5_group_pair", "evidence_class": "confirmed_byte_duplicate",
            "hold_reasons": [], "review_required": False,
        }],
        "incoming_metadata_only_candidate_pairs": [{
            "file_a": {"file_id": "inc1", "file_name": "A.wav", "cohort": "incoming", "md5": "md5-inc", "size": 100},
            "file_b": {"file_id": "act1", "file_name": "A.wav", "cohort": "active", "md5": "md5-a", "size": 100},
            "status": "HOLD_IDENTITY_REQUIRED", "confidence": "MEDIUM", "reason": "metadata_only_insufficient",
            "evidence_class": "metadata_candidate", "hold_reasons": ["identity_unresolved"],
            "review_required": True, "category": "incoming_metadata_candidate",
            "prior_metadata_status": "HOLD_IDENTITY_REQUIRED", "evidence": {},
        }],
        "incoming_cross_md5_matches": [], "incoming_intra_md5_matches": [],
    }
    p = tmp_path / "detailed.json"
    p.write_text(json.dumps(detailed), encoding="utf-8")
    review = build_duplicate_review(p, incoming_label="Electric Fox")
    assert review["auto_action"].startswith("none_no_ingestion")
    assert review["coverage_denominator"]["incoming_files"] == 1
    assert review["incoming_review_summary"]["incoming_files"] == 1
    assert review["incoming_review_summary"]["with_identity_hold"] == 1
    assert review["incoming_review_summary"]["confirmed_byte_duplicates_with_incoming"] == 0
    assert review["incoming_files"][0]["survivor_selected"] is None
    assert review["incoming_files"][0]["ingestion_authorised"] is False
    assert review["policy"]["incoming_electric_fox_remains_held"] is True
    assert review["policy"]["no_survivor_selection"] is True
    assert len(review["active_exact_byte_duplicate_groups"]) == 1
    assert sorted(review["active_exact_byte_duplicate_groups"][0]["file_ids"]) == ["act1", "act2"]
    assert len(duplicate_review_csv_rows(review)) == 1


def test_v303_cli_surface_menu_parity_and_no_mutation_when_menu_opened(tmp_path):
    cfg_dir = tmp_path / "cfg"
    db_path = tmp_path / "v3.db"
    repo = Path(__file__).resolve().parents[1]
    env = {"PYTHONPATH": str(repo), "PATH": "/usr/bin:/bin"}
    status = subprocess.run(
        [sys.executable, "-m", "musicvault", "v3", "status", "--config-dir", str(cfg_dir), "--db", str(tmp_path / "missing.db"), "--json"],
        cwd=repo, env=env, capture_output=True, text=True, timeout=30,
    )
    assert status.returncode in (0, 1) and "3.0.3.1" in status.stdout
    help_res = subprocess.run(
        [sys.executable, "-m", "musicvault", "v3", "--help"],
        cwd=repo, env=env, capture_output=True, text=True, timeout=30,
    )
    assert help_res.returncode == 0
    for cmd in ("plan-recovery", "execute-recovery", "sheet-preview", "sheet-exact-sync",
                "sheet-subgenre-preview", "duplicate-review"):
        assert cmd in help_res.stdout
    menu = subprocess.run(
        [sys.executable, "-m", "musicvault", "v3", "menu", "--config-dir", str(cfg_dir), "--db", str(db_path)],
        cwd=repo, env=env, input="0\n", capture_output=True, text=True, timeout=30,
    )
    assert menu.returncode == 0
    assert "V3.0.3.1" in menu.stdout
    for option in ("13. Preview metadata recovery", "14. Execute metadata recovery", "18. Execute parent routing pilot",
                   "19. Duplicate review compact export", "20. Execute filename cleansing pilot"):
        assert option in menu.stdout
    assert not db_path.exists()
    assert not (cfg_dir / ".env").exists()
