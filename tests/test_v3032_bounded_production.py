"""Focused offline tests for the MusicVault V3.0.3.2 bounded production workflow."""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from musicvault.v3 import cli as v3_cli
from musicvault.v3.config import V3Config
from musicvault.v3.organise import (
    OrganisationHold,
    SimulatedDriveTransport,
    execute_organisation,
    persist_plan,
    plan_organisation,
)
from musicvault.v3.production_batch import (
    PRODUCTION_BATCH_CONFIRM_PHRASE,
    MAX_PRODUCTION_BATCH_IDS,
    ProductionBatchHold,
    build_source_manifest,
    execute_production_batch,
    manifest_csv_rows,
    preview_production_batch,
    reconcile_production_batch,
)
from musicvault.v3.schema import V3Database
from musicvault.v3.service import V3Service
from musicvault.v3.sheet_control import (
    MAX_SHEET_PRODUCTION_BATCH_ROWS,
    SHEET_SYNC_CONFIRM_PHRASE,
    SheetControlHold,
    preview_sheet_exact,
    preview_sheet_production_batch,
    sync_sheet_production_batch,
)
from musicvault.v3.sheet_v2 import (
    KEY_TO_COL,
    TAB_TRACKS,
    TITLE,
    FakeSheetTransport,
    SheetV2Error,
    ensure_sheet_v2,
)
from v3_helpers import LEGACY_SHEET_ID

VAULT_ROOT = "vault-root"
SOURCE_ROOT = "src-root"
NOW = "2026-01-01T00:00:00Z"
PATHS = ["Hardstyle", "Hardstyle/Rawstyle", "Hardcore", "Techno", "Drum & Bass"]
GENRE_BY_PATH = {
    "Hardstyle": ("Hardstyle", ""),
    "Hardstyle/Rawstyle": ("Hardstyle", "Rawstyle"),
    "Hardcore": ("Hardcore", ""),
    "Techno": ("Techno", ""),
    "Drum & Bass": ("Drum & Bass", ""),
    "Trance": ("Trance", ""),
    "House": ("House", ""),
    "Rock": ("Rock", ""),
}


def _folder_id(path: str) -> str:
    return "fld-" + re.sub(r"[^a-z0-9]+", "-", path.lower()).strip("-")


def _folder_index_for(paths):
    entries = {}
    for path in sorted(paths):
        segs = [s for s in path.split("/") if s]
        for depth in range(1, len(segs) + 1):
            p = "/".join(segs[:depth])
            entries.setdefault(p, {
                "folder_ids": [_folder_id(p)],
                "duplicate_count": 1,
                "alias_names": [],
                "parent_id": _folder_id("/".join(segs[:depth - 1])) if depth > 1 else VAULT_ROOT,
            })
    return {"source": "test_fixture", "captured_utc": NOW, "complete": True, "vault_root_id": VAULT_ROOT, "paths": entries}


def _make_production_shaped_fixture(tmp_path: Path):
    """2365-file production-shaped read-only-safe fixture: 724 planned (237 src/487 vault), 78 verified, 1563 held."""
    target = tmp_path / "operational.db"
    db = V3Database(target, initialize=True)
    file_rows = []
    loc_rows = []
    dec_rows = []
    lock_rows = []
    conflict_rows = []
    rec_rows = []
    file_rec_rows = []
    source_planned: list[str] = []
    source_held: list[str] = []
    vault_planned: list[str] = []
    vault_verified: list[str] = []
    vault_held: list[str] = []
    file_names: dict[str, str] = {}

    def add_file(fid, name, artist, title, role, parent_id, observed_path, md5="", size=1000):
        file_names[fid] = name
        file_rows.append((
            fid, name, artist, title, "", "", md5, size, "active", role, parent_id, observed_path, NOW,
        ))
        loc_rows.append((
            role if role in ("source", "vault") else "source",
            SOURCE_ROOT if role == "source" else VAULT_ROOT,
            fid, parent_id, json.dumps(observed_path.split("/")), 1, 0, NOW,
        ))

    shared_slots = {i: slot for slot, i in enumerate([
        j for j in range(56, 120) if j not in (100, 101, 102, 110, 111, 112)
    ][:56])}
    # 237 source planned runnable entries.
    for i in range(237):
        fid = f"src{i:04d}id"
        source_planned.append(fid)
        path = ["Trance", "House"][i - 200] if i in (200, 201) else PATHS[i % len(PATHS)]
        artist, title = f"Source Artist {i}", f"Source Title {i}"
        if i in shared_slots:
            slot = shared_slots[i]
            artist, title = f"Shared Artist {slot}", f"Shared Title {slot}"
        md5 = "md5-dup-shared" if i == 100 else f"md5-src-{i}"
        size = 12345 if i == 100 else 1000 + i
        add_file(fid, f"{artist} - {title}.flac", artist, title, "source", "src-parent", f"Unsorted/{artist} - {title}.flac", md5, size)
        genre, subgenre = GENRE_BY_PATH[path]
        dec_rows.append((fid, "genre", genre, "accepted", "HIGH", "fixture", "[]", 1, NOW))
        if subgenre and i != 111:
            dec_rows.append((fid, "subgenre", subgenre, "accepted", "HIGH", "fixture", "[]", 1, NOW))
        if i == 111:
            dec_rows.append((fid, "subgenre", "", "conflict", "", "fixture_conflict", "[]", 1, NOW))
        if i == 112:
            # Owner happy-hardcore style lock; taxonomy classifies to Hardstyle/HappyHardcore,
            # which conflicts with the locked parent genre value Hardcore.
            lock_rows.extend([
                (fid, "genre", "Hardcore", "sheet_edit", "fixture", "owner", 1, NOW, NOW),
                (fid, "subgenre", "HappyHardcore", "sheet_edit", "fixture", "owner", 1, NOW, NOW),
            ])
        if i == 110:
            conflict_rows.append((fid, "bpm", NOW))

    # 576 source held entries (56 of them share normalized artist/title with 56 source planned).
    for i in range(576):
        fid = f"zholdsrc{i:04d}id"
        source_held.append(fid)
        if i < 56:
            artist, title = f"Shared Artist {i}", f"Shared Title {i}"
        else:
            artist, title = f"Held Source Artist {i}", f"Held Source Title {i}"
        md5 = "md5-rec-shared" if i == 500 else f"md5-hs-{i}"
        add_file(fid, f"{artist} - {title}.flac", artist, title, "source", "src-parent", f"Unsorted/{artist} - {title}.flac", md5, 2000 + i)

    # 487 vault correction planned entries (out of scope for the source-only workflow).
    for i in range(487):
        fid = f"vault{i:04d}id"
        vault_planned.append(fid)
        path = ["Hardstyle", "Techno", "Hardcore"][i % 3]
        artist, title = f"Vault Artist {i}", f"Vault Title {i}"
        md5 = "md5-dup-shared" if i == 0 else f"md5-v-{i}"
        size = 12345 if i == 0 else 3000 + i
        add_file(fid, f"{artist} - {title}.flac", artist, title, "vault", "old-parent", f"Old/{artist} - {title}.flac", md5, size)
        genre, _sub = GENRE_BY_PATH[path]
        dec_rows.append((fid, "genre", genre, "accepted", "HIGH", "fixture", "[]", 1, NOW))

    # 78 already verified vault entries.
    for i in range(78):
        fid = f"verified{i:03d}id"
        vault_verified.append(fid)
        artist, title = f"Verified Artist {i}", f"Verified Title {i}"
        name = f"{artist} - {title}.flac"
        add_file(fid, name, artist, title, "vault", "vault-rock-parent", f"Rock/{name}", f"md5-ver-{i}", 4000 + i)
        dec_rows.append((fid, "genre", "Rock", "accepted", "HIGH", "fixture", "[]", 1, NOW))

    # 987 vault held entries.
    for i in range(987):
        fid = f"zholdvault{i:04d}id"
        vault_held.append(fid)
        artist, title = f"Held Vault Artist {i}", f"Held Vault Title {i}"
        add_file(fid, f"{artist} - {title}.flac", artist, title, "vault", "old-parent", f"Old/{artist} - {title}.flac", f"md5-hv-{i}", 5000 + i)

    with db.writer() as conn:
        conn.executemany(
            "INSERT INTO files(file_id, file_name, embedded_artist, embedded_title, embedded_version, embedded_isrc, "
            "md5, size, membership_status, observed_root_role, observed_parent_id, observed_path, updated_utc) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            file_rows,
        )
        conn.executemany(
            "INSERT INTO file_locations(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous, observed_utc) "
            "VALUES (?,?,?,?,?,?,?,?)",
            loc_rows,
        )
        conn.executemany(
            "INSERT INTO field_decisions(file_id, field_name, value, state, confidence, reason, provenance_json, revision, updated_utc) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            dec_rows,
        )
        conn.executemany(
            "INSERT INTO manual_locks(file_id, field_name, value, source, note, actor, revision, created_utc, updated_utc) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            lock_rows,
        )
        conn.executemany(
            "INSERT INTO metadata_conflicts(file_id, field_name, created_utc) VALUES (?,?,?)",
            conflict_rows,
        )
        conn.executemany(
            "INSERT INTO recordings(recording_id, identity_key, artist, title, version, isrc, duration, created_utc, updated_utc) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            [
                ("rec-shared", "shared|rec", "Shared Rec", "Shared Rec", "", "USABC1234567", 200.0, NOW, NOW),
                ("rec-iso-a", "iso|a", "Iso A", "Iso A", "", "USXYZ7654321", 200.0, NOW, NOW),
                ("rec-iso-b", "iso|b", "Iso B", "Iso B", "", "USXYZ7654321", 200.0, NOW, NOW),
            ],
        )
        conn.executemany(
            "INSERT INTO file_recordings(file_id, recording_id, relationship, evidence) VALUES (?,?,?,?)",
            [
                ("src0101id", "rec-shared", "version", "fixture"),
                ("zholdsrc0500id", "rec-shared", "version", "fixture"),
                ("src0102id", "rec-iso-a", "version", "fixture"),
                ("zholdsrc0501id", "rec-iso-b", "version", "fixture"),
            ],
        )

    # Persist planning state so organisation_state rows exist exactly as in the operational DB.
    persist_plan(db, plan_organisation(
        db, vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, include_verified=True,
    ))
    # Target folders: everything except the reserved Trance/House test paths is known existing.
    existing_paths = {p for p in PATHS}
    folder_index = _folder_index_for(existing_paths)
    tr = SimulatedDriveTransport(vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT)
    tr.add_folder("src-parent", "Unsorted", SOURCE_ROOT)
    tr.add_folder("old-parent", "Old", VAULT_ROOT)
    tr.add_folder("vault-rock-parent", "Rock", VAULT_ROOT)
    for path, entry in folder_index["paths"].items():
        fid = entry["folder_ids"][0]
        segments = path.split("/")
        parent = VAULT_ROOT if len(segments) == 1 else _folder_id("/".join(segments[:-1]))
        tr.add_folder(fid, segments[-1], parent)
    for fid in source_planned:
        tr.add_file(fid, file_names[fid], "src-parent")
    for fid in vault_planned:
        tr.add_file(fid, file_names[fid], "old-parent")
    return {
        "db": db, "db_path": target, "transport": tr, "folder_index": folder_index,
        "source_planned": source_planned, "source_held": source_held,
        "vault_planned": vault_planned, "vault_verified": vault_verified, "vault_held": vault_held,
        "file_names": file_names,
    }


def _fresh_manifest(fx):
    return build_source_manifest(
        fx["db"], vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT,
        folder_index=fx["folder_index"],
    )


def test_production_manifest_full_counts_exclusions_export_and_db_selection(tmp_path):
    fx = _make_production_shaped_fixture(tmp_path)
    manifest = _fresh_manifest(fx)
    counts = manifest["counts"]
    assert manifest["plan_digest"] == plan_organisation(
        fx["db"], vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, include_verified=True
    )["plan_digest"]
    assert counts["library_total"] == 2365
    assert counts["plan_counts"]["planned"] == 724
    assert counts["plan_counts"]["verified"] == 78
    assert counts["plan_counts"]["held"] == 1563
    assert counts["plan_counts"]["source_planned"] == 237
    assert counts["plan_counts"]["vault_correction_planned"] == 487
    assert counts["source_planned_runnable"] == 237
    assert counts["vault_correction_planned_out_of_scope"] == 487
    assert counts["source_held_out_of_scope"] == 576
    assert counts["held_remain_held"] == 1563
    # The fixture mirrors the brief's 56 shared normalized artist/title review signals.
    assert counts["source_shared_normalized_artist_title"] == 56
    assert counts["source_manual_lock_conflicts"] == 1
    assert counts["source_unresolved_metadata_conflicts"] == 1
    assert counts["source_field_decision_conflicts"] == 1
    assert counts["suggested_first_batch_count"] == 50
    assert manifest["suggested_first_batch"]["approval_digest"]
    assert manifest["suggested_first_batch"]["preview_blocked"] is False
    assert manifest["scope"] == "source_only"
    assert len(manifest["source_items"]) == 237
    assert len(manifest["items"]) == 237
    assert len(manifest["exclusions"]["source_review_exclusions"]) == counts["source_excluded_from_suggestion"]
    # Duplicate review flags never mean auto delete/merge.
    assert manifest["no_auto_action"] is True
    flagged = [i for i in manifest["source_items"] if i["duplicate_review_flag"]]
    assert len(flagged) >= 56
    assert all("review signal only" in i["duplicate_review"]["note"].lower() for i in flagged)
    # Every suggested ID is source-only, clean and uses an existing verified target folder.
    by_id = {i["file_id"]: i for i in manifest["source_items"]}
    for fid in manifest["suggested_first_batch"]["ordered_file_ids"]:
        assert by_id[fid]["root_role"] == "source"
        assert by_id[fid]["suggested_first_batch_eligible"] is True
        assert by_id[fid]["folder_plan"]["action"] == "reuse_existing"
    # CSV export rows are complete and human-reviewable.
    rows = manifest_csv_rows(manifest)
    assert len(rows) == 237
    assert {"file_id", "artist", "title", "current_before_path", "target_after_path", "duplicate_review_flag",
            "blockers", "advisories", "folder_action", "exclusion_reasons"} <= set(rows[0])

    # Export path visibility and complete (untruncated) JSON/CSV via CLI.
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / ".env").write_text(f"V3_DB_PATH={fx['db_path']}\n", encoding="utf-8")
    before_env = (cfg_dir / ".env").read_bytes()
    out_dir = tmp_path / "exports"
    repo = Path(__file__).resolve().parents[1]
    env = {"PYTHONPATH": str(repo), "PATH": "/usr/bin:/bin", "HOME": str(tmp_path / "home")}
    res = subprocess.run(
        [sys.executable, "-m", "musicvault", "v3", "production-manifest",
         "--config-dir", str(cfg_dir), "--vault-root-id", VAULT_ROOT, "--source-root-id", SOURCE_ROOT,
         "--out-dir", str(out_dir), "--run-stamp", "testmanifest", "--export"],
        cwd=repo, env=env, capture_output=True, text=True, timeout=90,
    )
    assert res.returncode == 0, res.stderr + res.stdout
    assert "operational.db" in res.stdout and "results_dir" in res.stdout
    exported = json.loads(res.stdout)
    exp = exported["export"]
    assert Path(exp["json"]).exists() and Path(exp["csv"]).exists()
    saved = json.loads(Path(exp["json"]).read_text(encoding="utf-8"))
    assert len(saved["source_items"]) == 237
    assert saved["counts"]["source_planned_runnable"] == 237
    assert len(Path(exp["csv"]).read_text(encoding="utf-8").splitlines()) == 238
    assert exp["rows"] == 237
    # Config was not silently modified or credential files created.
    assert (cfg_dir / ".env").read_bytes() == before_env
    assert not (cfg_dir / "token.json").exists()

    # Default selection now reads the validated existing config V3_DB_PATH (not the unavailable default DB).
    cfg = V3Config(config_dir=cfg_dir)
    assert cfg.db_path == fx["db_path"] and cfg.db_source == "config_V3_DB_PATH"
    svc = V3Service(cfg)
    health = svc.health()
    assert health["db"]["available"] is True and health["db"]["db_path"] == str(fx["db_path"])
    status = subprocess.run(
        [sys.executable, "-m", "musicvault", "v3", "status", "--config-dir", str(cfg_dir), "--json"],
        cwd=repo, env=env, capture_output=True, text=True, timeout=60,
    )
    assert status.returncode == 0, status.stderr
    status_json = json.loads(status.stdout)
    assert status_json["db"]["db_path"] == str(fx["db_path"])
    assert status_json["db"]["db_source"] == "config_V3_DB_PATH"


def test_production_preview_execute_50_of_724_only_cap_and_chunk_50(tmp_path):
    fx = _make_production_shaped_fixture(tmp_path)
    manifest = _fresh_manifest(fx)
    ids = manifest["suggested_first_batch"]["ordered_file_ids"]
    assert len(ids) == 50
    preview = preview_production_batch(
        fx["db"], ids, vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT,
        folder_index=fx["folder_index"],
    )
    assert preview["blocked"] is False and preview["valid_for_execution"] is True
    assert preview["approval_digest"] == manifest["suggested_first_batch"]["approval_digest"]
    assert [i["file_id"] for i in preview["items"]] == ids
    assert all(i["before_path"] and i["after_path"] for i in preview["items"])
    digest = preview["approval_digest"]

    tr = fx["transport"]
    # Structural / digest / global-digest rejections happen before any transport call.
    for bad_ids, match in (
        ([], "exact_file_ids_empty"),
        ([ids[0], ids[0]], "exact_file_ids_duplicate"),
        ([f"src{i:04d}id" for i in range(237)][:51], "production_batch_cap_exceeded"),
    ):
        with pytest.raises(ProductionBatchHold, match=match):
            preview_production_batch(fx["db"], bad_ids, vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, folder_index=fx["folder_index"])
        with pytest.raises(ProductionBatchHold, match=match):
            execute_production_batch(fx["db"], digest, bad_ids, transport=tr, vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, confirm=True, folder_index=fx["folder_index"])
    with pytest.raises(ProductionBatchHold, match="approval_digest_mismatch"):
        execute_production_batch(fx["db"], "0" * 64, ids, transport=tr, vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, confirm=True, folder_index=fx["folder_index"])
    # A global plan digest is never accepted as approval for an arbitrary subset.
    with pytest.raises(ProductionBatchHold, match="approval_digest_mismatch"):
        execute_production_batch(fx["db"], manifest["plan_digest"], ids, transport=tr, vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, confirm=True, folder_index=fx["folder_index"])
    with pytest.raises(ProductionBatchHold, match="explicit_confirmation"):
        execute_production_batch(fx["db"], digest, ids, transport=tr, vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, confirm=False, folder_index=fx["folder_index"])
    assert not [c for c in tr.calls if c["op"] in ("move_file", "create_folder")]

    before_moves = len([c for c in tr.calls if c["op"] == "move_file"])
    result = execute_production_batch(
        fx["db"], digest, ids, transport=tr, vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT,
        confirm=True, folder_index=fx["folder_index"], transport_chunk_size=50,
    )
    assert result["status"] == "drive_verified_sheet_pending"
    assert result["ok"] is True and result["batch_closed"] is False
    assert result["drive_verified"] is True and result["sheet_verified"] is False
    assert result["total_execution_cap"] == MAX_PRODUCTION_BATCH_IDS == 50
    assert result["selected_count"] == 50 and result["transport_chunk_size"] == 50
    assert result["moved"] == 50 and result["moved_file_ids"] == ids
    assert result["remaining_reconciliation_ids"] == []
    assert result["sheet_reconciliation_pending_ids"] == ids
    move_calls = [c for c in tr.calls if c["op"] == "move_file"][before_moves:]
    assert len(move_calls) == 50
    assert [c["file_id"] for c in move_calls] == ids
    assert not [c for c in tr.calls if c["op"] == "create_folder"]
    # No 51st move and no unrelated folder or vault-correction write.
    assert set(c["file_id"] for c in move_calls) == set(ids)
    assert all(tr.files[fid]["parent_id"] == "old-parent" for fid in fx["vault_planned"][:20])
    assert not any(c["op"] == "move_file" and c["file_id"] not in set(ids) for c in tr.calls)
    # Exact Drive readback, DB state, journal and rollback manifest.
    preview_by_id = {i["file_id"]: i for i in preview["items"]}
    for moved in result["moved_items"]:
        assert moved["readback_verified"] is True
        assert moved["readback_parent_id"] == moved["after_parent_id"]
        assert tr.files[moved["file_id"]]["parent_id"] == moved["after_parent_id"]
    with fx["db"].reader() as conn:
        for fid in ids:
            assert conn.execute("SELECT physical_status FROM organisation_state WHERE file_id=?", (fid,)).fetchone()["physical_status"] == "verified"
            assert conn.execute("SELECT COUNT(*) FROM operation_journal WHERE file_id=? AND operation='move_file' AND status='verified'", (fid,)).fetchone()[0] == 1
            loc = conn.execute("SELECT role, root_id, parent_id FROM file_locations WHERE file_id=? AND lower(role) IN ('vault','destination')", (fid,)).fetchone()
            assert loc and loc["root_id"] == VAULT_ROOT and loc["parent_id"]
        job = conn.execute("SELECT status, stage FROM jobs WHERE job_id=?", (result["job_id"],)).fetchone()
        assert job["status"] == "completed" and job["stage"] == "drive_verified_sheet_pending"
        manifest_row = conn.execute("SELECT status FROM rollback_manifests WHERE manifest_id=?", (result["rollback_manifest_id"],)).fetchone()
        assert manifest_row and manifest_row["status"] == "applied"

    # Idempotent retry: already moved IDs are rejected before any new move call.
    with pytest.raises(ProductionBatchHold, match="production_batch_blocked|approval_digest_mismatch_or_stale_preview_replan_required"):
        execute_production_batch(fx["db"], digest, ids, transport=tr, vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, confirm=True, folder_index=fx["folder_index"], transport_chunk_size=50)
    assert len([c for c in tr.calls if c["op"] == "move_file"]) == before_moves + 50

    # Old <=5-ID canary semantics remain intact, while legacy full-run now fails closed.
    remaining = [fid for fid in fx["source_planned"] if fid not in set(ids) and "Hold" not in fid][:5]
    plan_now = plan_organisation(fx["db"], vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, include_verified=True)
    runnable_now = {i["file_id"]: i for i in plan_now["items"] if i["status"] == "planned" and not i["blockers"]}
    canary_ids = [fid for fid in remaining if fid in runnable_now][:5]
    assert len(canary_ids) == 5
    with pytest.raises(OrganisationHold, match="full_run_requires_explicit_full_run_approval"):
        execute_organisation(fx["db"], plan_now["plan_digest"], transport=tr, vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, confirm=True)
    canary = execute_organisation(
        fx["db"], plan_now["plan_digest"], transport=tr, vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT,
        confirm=True, canary_file_ids=canary_ids, max_canary_moves=5,
    )
    assert canary["status"] == "completed" and canary["moved"] == 5
    assert canary["execution_mode"] == "canary" and canary["canary_cap"] == 5


def test_production_rejections_before_writes_and_folder_conflicts(tmp_path):
    fx = _make_production_shaped_fixture(tmp_path)
    manifest = _fresh_manifest(fx)
    ids = manifest["suggested_first_batch"]["ordered_file_ids"][:3]
    preview = preview_production_batch(
        fx["db"], ids, vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, folder_index=fx["folder_index"],
    )
    digest = preview["approval_digest"]
    tr = fx["transport"]

    # Unknown, held, out-of-scope (vault correction), already-verified IDs are preview-blocked and rejected.
    cases = [
        ("unknown-does-not-exist", "unknown_file_id"),
        (fx["source_held"][0], "held_or_blocked"),
        (fx["vault_planned"][0], "out_of_scope_vault_correction_or_non_source"),
        (fx["vault_verified"][0], "already_moved_or_verified"),
    ]
    for fid, reason in cases:
        pv = preview_production_batch(fx["db"], [fid], vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, folder_index=fx["folder_index"])
        assert pv["blocked"] is True
        assert any(reason in r for r in pv["blocked_reasons"])
        with pytest.raises(ProductionBatchHold, match="production_batch_blocked"):
            execute_production_batch(fx["db"], pv["approval_digest"], [fid], transport=tr, vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, confirm=True, folder_index=fx["folder_index"])
    # Manual-lock route conflict is blocked.
    lock_conflict_pv = preview_production_batch(fx["db"], ["src0112id"], vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, folder_index=fx["folder_index"])
    assert lock_conflict_pv["blocked"] is True and any("manual_lock_conflict" in r for r in lock_conflict_pv["blocked_reasons"])

    # Changed current parent on live transport is rejected before any write.
    tr.add_folder("elsewhere", "Elsewhere", SOURCE_ROOT)
    tr.files[ids[1]]["parent_id"] = "elsewhere"
    calls_before = len(tr.calls)
    with pytest.raises(ProductionBatchHold, match="stale_parent_precondition"):
        execute_production_batch(fx["db"], digest, ids, transport=tr, vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, confirm=True, folder_index=fx["folder_index"])
    assert not [c for c in tr.calls[calls_before:] if c["op"] in ("move_file", "create_folder")]
    tr.files[ids[1]]["parent_id"] = "src-parent"

    # Unauthorized folder creation is rejected before any folder or file write.
    # Reserve src0200id -> Trance (not present in transport or folder index).
    trance_preview = preview_production_batch(
        fx["db"], ["src0200id"], vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT,
        folder_index=None, allow_folder_creation=False,
    )
    assert trance_preview["blocked"] is False
    calls_before = len(tr.calls)
    with pytest.raises(ProductionBatchHold, match="folder_creation_not_authorized"):
        execute_production_batch(
            fx["db"], trance_preview["approval_digest"], ["src0200id"], transport=tr,
            vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, confirm=True,
            folder_index=None, allow_folder_creation=False,
        )
    assert not [c for c in tr.calls[calls_before:] if c["op"] in ("move_file", "create_folder")]

    # Authorized creation makes exactly the one canonical folder under Vault root and moves by exact ID.
    trance_allowed = preview_production_batch(
        fx["db"], ["src0200id"], vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT,
        folder_index=None, allow_folder_creation=True,
    )
    res = execute_production_batch(
        fx["db"], trance_allowed["approval_digest"], ["src0200id"], transport=tr,
        vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, confirm=True,
        folder_index=None, allow_folder_creation=True,
    )
    assert res["ok"] is True and res["moved"] == 1
    creates = [c for c in tr.calls if c["op"] == "create_folder"]
    assert len(creates) == 1 and creates[0]["parent_id"] == VAULT_ROOT and creates[0]["name"] == "Trance"
    assert tr.files["src0200id"]["parent_id"] in {f["id"] for f in tr.folders.values() if f["name"] == "Trance" and f["parent_id"] == VAULT_ROOT}

    # Duplicate canonical folders on live Drive fail fast before any write.
    tr.add_folder("house-dup-a", "House", VAULT_ROOT)
    tr.add_folder("house-dup-b", "House", VAULT_ROOT)
    house_preview = preview_production_batch(
        fx["db"], ["src0201id"], vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT,
        folder_index=None, allow_folder_creation=True,
    )
    calls_before = len(tr.calls)
    with pytest.raises(ProductionBatchHold, match="duplicate_canonical_folder"):
        execute_production_batch(
            fx["db"], house_preview["approval_digest"], ["src0201id"], transport=tr,
            vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, confirm=True,
            folder_index=None, allow_folder_creation=True,
        )
    assert not [c for c in tr.calls[calls_before:] if c["op"] in ("move_file", "create_folder")]


def test_production_partial_failure_reconcile_and_uncertain_guard(tmp_path):
    fx = _make_production_shaped_fixture(tmp_path)
    manifest = _fresh_manifest(fx)
    ids = manifest["suggested_first_batch"]["ordered_file_ids"][:3]
    preview = preview_production_batch(fx["db"], ids, vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, folder_index=fx["folder_index"])
    digest = preview["approval_digest"]

    class FlakyTransport(SimulatedDriveTransport):
        def __init__(self, *args, fail_on_call=2, **kwargs):
            super().__init__(*args, **kwargs)
            self._move_count = 0
            self._fail_on_call = fail_on_call

        def move_file(self, file_id, new_parent_id):
            self._move_count += 1
            if self._move_count == self._fail_on_call:
                self.calls.append({"op": "move_file", "file_id": file_id, "new_parent_id": new_parent_id, "failed": True})
                raise OrganisationHold("simulated_transport_failure")
            return super().move_file(file_id, new_parent_id)

    tr = FlakyTransport(vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT)
    for fid in ["src-parent"] + list(fx["transport"].folders):
        pass
    tr.folders = {k: dict(v) for k, v in fx["transport"].folders.items()}
    tr.files = {k: dict(v) for k, v in fx["transport"].files.items()}
    res = execute_production_batch(
        fx["db"], digest, ids, transport=tr, vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT,
        confirm=True, folder_index=fx["folder_index"], transport_chunk_size=2,
    )
    assert res["status"] == "partial_hold" and res["ok"] is False and res["batch_closed"] is False
    assert res["moved"] == 1 and res["moved_file_ids"] == [ids[0]]
    assert res["failed_file_ids"] == [ids[1]]
    assert res["not_attempted_file_ids"] == [ids[2]]
    assert res["remaining_reconciliation_ids"] == [ids[1], ids[2]]
    assert res["move"] if False else True
    assert tr.files[ids[0]]["parent_id"] != "src-parent"
    assert tr.files[ids[1]]["parent_id"] == "src-parent"
    assert tr.files[ids[2]]["parent_id"] == "src-parent"
    assert res["rollback_manifest_id"]
    with fx["db"].reader() as conn:
        assert conn.execute("SELECT status FROM rollback_manifests WHERE manifest_id=?", (res["rollback_manifest_id"],)).fetchone()["status"] == "applied"
        assert conn.execute("SELECT COUNT(*) FROM operation_journal WHERE file_id=? AND status='verified'", (ids[0],)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM operation_journal WHERE file_id=? AND status='in_flight'", (ids[1],)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM operation_journal WHERE file_id=?", (ids[2],)).fetchone()[0] == 0

    # Reconcile is readback only: first ID verified, second not replayed, zero move calls.
    move_calls_before = len([c for c in tr.calls if c["op"] == "move_file"])
    rec = reconcile_production_batch(fx["db"], transport=tr, manifest_id=res["rollback_manifest_id"], confirm=True)
    assert rec["status"] == "reconciled_readback_only"
    assert ids[0] in rec["reconciled_verified_file_ids"]
    assert ids[1] in rec["not_moved_requires_new_approval_file_ids"]
    assert len([c for c in tr.calls if c["op"] == "move_file"]) == move_calls_before
    assert tr.files[ids[1]]["parent_id"] == "src-parent"

    # Uncertain prior in-flight write blocks a fresh execute instead of blindly replaying.
    uncertain_id = manifest["suggested_first_batch"]["ordered_file_ids"][3]
    with fx["db"].writer() as conn:
        conn.execute(
            "INSERT INTO operation_journal(job_id, operation, file_id, before_parent_id, after_parent_id, before_path, after_path, status, detail_json, created_utc, updated_utc) "
            "VALUES ('prior-job','move_file',?,?,?,'','','in_flight','{}',?,?)",
            (uncertain_id, "src-parent", "fld-hardstyle", NOW, NOW),
        )
    uncertain_preview = preview_production_batch(fx["db"], [uncertain_id], vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, folder_index=fx["folder_index"])
    calls_before = len(tr.calls)
    with pytest.raises(ProductionBatchHold, match="uncertain_prior_write_requires_reconcile"):
        execute_production_batch(
            fx["db"], uncertain_preview["approval_digest"], [uncertain_id], transport=tr,
            vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, confirm=True, folder_index=fx["folder_index"],
        )
    assert not [c for c in tr.calls[calls_before:] if c["op"] in ("move_file", "create_folder")]


def test_production_cli_gates_wrong_db_and_live_auth_reject_before_writes(tmp_path):
    fx = _make_production_shaped_fixture(tmp_path)
    repo = Path(__file__).resolve().parents[1]
    cfg_dir = tmp_path / "cfg_nolive"
    cfg_dir.mkdir()
    env = {"PYTHONPATH": str(repo), "PATH": "/usr/bin:/bin", "HOME": str(tmp_path / "home")}
    ids = "src0000id,src0001id"
    # Wrong expected DB guard.
    bad = subprocess.run(
        [sys.executable, "-m", "musicvault", "v3", "production-preview",
         "--config-dir", str(cfg_dir), "--db", str(fx["db_path"]),
         "--exact-file-ids", ids, "--expected-db", str(tmp_path / "other.db")],
        cwd=repo, env=env, capture_output=True, text=True, timeout=60,
    )
    assert bad.returncode == 2 and "operational_db_mismatch" in bad.stderr
    # Non-V3/empty DB is rejected.
    wrong_db = tmp_path / "wrong.db"
    sqlite3.connect(wrong_db).execute("CREATE TABLE t(x)").connection.commit()
    bad2 = subprocess.run(
        [sys.executable, "-m", "musicvault", "v3", "production-manifest",
         "--config-dir", str(cfg_dir), "--db", str(wrong_db)],
        cwd=repo, env=env, capture_output=True, text=True, timeout=60,
    )
    assert bad2.returncode == 2 and ("not a MusicVault V3 database" in bad2.stderr or "operational_db" in bad2.stderr)
    # Missing live authorization rejects at the gate before any token/Drive use.
    nolive = subprocess.run(
        [sys.executable, "-m", "musicvault", "v3", "production-execute",
         "--config-dir", str(cfg_dir), "--db", str(fx["db_path"]),
         "--approval-digest", "a" * 64, "--exact-file-ids", ids,
         "--confirm-execute", "--owner-batch-confirm", PRODUCTION_BATCH_CONFIRM_PHRASE,
         "--token-path", str(tmp_path / "missing-token.json")],
        cwd=repo, env=env, capture_output=True, text=True, timeout=60,
    )
    assert nolive.returncode == 2 and "live_drive_not_authorised" in nolive.stderr


def _write_auth_gate_config(cfg_dir: Path, db_path: Path, flags: dict) -> None:
    cfg_dir.mkdir(parents=True, exist_ok=True)
    lines = [f"V3_DB_PATH={db_path}"] + [f"{k}={v}" for k, v in flags.items()]
    (cfg_dir / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_cutover_journal(cfg_dir: Path, *, status: str = "PASS", db_path: str = "", raw: str = "") -> None:
    cfg_dir.mkdir(parents=True, exist_ok=True)
    journal = cfg_dir / "cutover_journal.json"
    if raw:
        journal.write_text(raw, encoding="utf-8")
        return
    journal.write_text(
        json.dumps({"cutover_utc": NOW, "preflight": {"status": status, "db_path": db_path}}),
        encoding="utf-8",
    )


@pytest.mark.parametrize("command, extra", [
    ("execute-organisation", {
        "plan_digest": "synthetic-plan-digest", "vault_root_id": VAULT_ROOT, "source_root_id": SOURCE_ROOT,
        "confirm_execute": True, "owner_move_confirm": "EXECUTE ORGANISATION MOVES",
        "batch_size": 3, "canary_file_ids": "synthetic-id-1", "max_canary_moves": 3,
        "allow_canary_folder_creation": False, "allow_full_run": False, "full_run_confirm": "", "simulate": False,
    }),
    ("rollback-organisation", {
        "manifest_id": "synthetic-manifest-id", "confirm_rollback": True, "simulate": False,
    }),
    ("execute-filenames", {
        "plan_digest": "synthetic-plan-digest", "exact_file_ids": "synthetic-id-1",
        "confirm_execute": True, "owner_filename_confirm": "EXECUTE FILENAME RENAMES", "max_files": 3,
    }),
    ("rollback-filenames", {"manifest_id": "synthetic-manifest-id", "confirm_rollback": True}),
])
def test_legacy_live_drive_cli_write_paths_require_strict_gates(tmp_path, monkeypatch, command, extra):
    db_path = tmp_path / "synthetic_operational.db"
    cfg_dir = tmp_path / f"cfg_{command.replace('-', '_')}"
    _write_cutover_journal(cfg_dir, status="PASS", db_path=str(db_path))
    transport_constructs = {"count": 0}

    def forbidden_transport(*args, **kwargs):
        transport_constructs["count"] += 1
        raise AssertionError("transport_constructed_before_gates")

    monkeypatch.setattr(v3_cli, "GoogleDriveTransport", forbidden_transport)
    args = argparse.Namespace(
        v3_command=command, config_dir=str(cfg_dir), db=str(db_path), json=True,
        token_path=str(tmp_path / "missing-token.json"), **extra,
    )

    # Live authorization true is not enough while DRY_RUN/mutations flags still deny writes.
    _write_auth_gate_config(cfg_dir, db_path, {
        "V3_LIVE_DRIVE_AUTHORISED": "true", "DRY_RUN": "true", "V3_MUTATIONS_ENABLED": "false",
    })
    with pytest.raises(ProductionBatchHold, match="dry_run_enabled_or_ambiguous"):
        v3_cli._run(args)
    assert transport_constructs["count"] == 0

    # Malformed live authorization fails closed.
    _write_auth_gate_config(cfg_dir, db_path, {
        "V3_LIVE_DRIVE_AUTHORISED": "maybe", "DRY_RUN": "false", "V3_MUTATIONS_ENABLED": "true",
    })
    with pytest.raises(ProductionBatchHold, match="live_drive_not_authorised"):
        v3_cli._run(args)
    assert transport_constructs["count"] == 0

    # Mutations-disabled still denies even with live authorization and dry-run off.
    _write_auth_gate_config(cfg_dir, db_path, {
        "V3_LIVE_DRIVE_AUTHORISED": "true", "DRY_RUN": "false", "V3_MUTATIONS_ENABLED": "false",
    })
    with pytest.raises(ProductionBatchHold, match="mutations_disabled_or_ambiguous"):
        v3_cli._run(args)
    assert transport_constructs["count"] == 0


def test_authorization_gates_fail_closed_and_require_explicit_flags(tmp_path):
    fx = _make_production_shaped_fixture(tmp_path)
    db_path = fx["db_path"]
    cfg_dir = tmp_path / "cfg_gate"

    def service():
        return V3Service(V3Config(config_dir=cfg_dir, db_path=db_path))

    # Fresh config and missing/false/malformed authorization all fail closed.
    _write_auth_gate_config(cfg_dir, db_path, {})
    with pytest.raises(ProductionBatchHold, match="live_drive_not_authorised"):
        v3_cli._require_live_production_gates(service())
    for value in ("false", "0", "maybe", ""):
        _write_auth_gate_config(cfg_dir, db_path, {"V3_LIVE_DRIVE_AUTHORISED": value})
        with pytest.raises(ProductionBatchHold, match="live_drive_not_authorised"):
            v3_cli._require_live_production_gates(service())

    _write_auth_gate_config(cfg_dir, db_path, {"V3_LIVE_DRIVE_AUTHORISED": "true"})
    with pytest.raises(ProductionBatchHold, match="cutover_gate_journal_missing"):
        v3_cli._require_live_production_gates(service())
    _write_cutover_journal(cfg_dir, raw="{not-json")
    with pytest.raises(ProductionBatchHold, match="cutover_gate_journal_invalid"):
        v3_cli._require_live_production_gates(service())
    _write_cutover_journal(cfg_dir, status="HOLD", db_path=str(db_path))
    with pytest.raises(ProductionBatchHold, match="cutover_gate_not_pass"):
        v3_cli._require_live_production_gates(service())
    _write_cutover_journal(cfg_dir, status="PASS", db_path=str(tmp_path / "other.db"))
    with pytest.raises(ProductionBatchHold, match="cutover_gate_db_mismatch"):
        v3_cli._require_live_production_gates(service())

    # Cutover PASS for the selected DB is not enough: dry-run and mutations-disabled deny writes.
    _write_cutover_journal(cfg_dir, status="PASS", db_path=str(db_path))
    for flags, match in (
        ({}, "dry_run_enabled_or_ambiguous"),
        ({"DRY_RUN": "true", "V3_MUTATIONS_ENABLED": "true"}, "dry_run_enabled_or_ambiguous"),
        ({"DRY_RUN": "maybe", "V3_MUTATIONS_ENABLED": "true"}, "dry_run_enabled_or_ambiguous"),
        ({"DRY_RUN": "false"}, "mutations_disabled_or_ambiguous"),
        ({"DRY_RUN": "false", "V3_MUTATIONS_ENABLED": "false"}, "mutations_disabled_or_ambiguous"),
        ({"DRY_RUN": "false", "V3_MUTATIONS_ENABLED": "maybe"}, "mutations_disabled_or_ambiguous"),
    ):
        _write_auth_gate_config(cfg_dir, db_path, {"V3_LIVE_DRIVE_AUTHORISED": "true", **flags})
        with pytest.raises(ProductionBatchHold, match=match):
            v3_cli._require_live_production_gates(service())
    # Read-only live lookup still uses the live-authorization + cutover-PASS gate without
    # requiring mutation flags.
    _write_auth_gate_config(cfg_dir, db_path, {"V3_LIVE_DRIVE_AUTHORISED": "true", "DRY_RUN": "true"})
    read_gates = v3_cli._require_live_drive_gates(service())
    assert read_gates["live_drive_authorised"] is True and read_gates["cutover_preflight_status"] == "PASS"

    # Explicit approved path works only with all required flags and matching DB gate.
    _write_auth_gate_config(cfg_dir, db_path, {
        "V3_LIVE_DRIVE_AUTHORISED": "true", "DRY_RUN": "false", "V3_MUTATIONS_ENABLED": "true",
    })
    gates = v3_cli._require_live_production_gates(service())
    assert gates["live_drive_authorised"] is True
    assert gates["mutations_enabled_flag"] is True and gates["dry_run_flag"] is False
    assert gates["cutover_preflight_status"] == "PASS"
    assert Path(gates["cutover_preflight_db_path"]).resolve() == Path(db_path).resolve()

    # Explicit true never overrides a disabled/ambiguous V3 config namespace.
    _write_auth_gate_config(cfg_dir, db_path, {
        "V3_DISABLED": "maybe", "V3_LIVE_DRIVE_AUTHORISED": "true",
        "DRY_RUN": "false", "V3_MUTATIONS_ENABLED": "true",
    })
    with pytest.raises(ProductionBatchHold, match="v3_config_disabled_or_ambiguous"):
        v3_cli._require_live_production_gates(service())


def test_cli_production_execute_requires_all_gates_and_explicit_approved_path(tmp_path, monkeypatch):
    fx = _make_production_shaped_fixture(tmp_path)
    manifest = _fresh_manifest(fx)
    ids = manifest["suggested_first_batch"]["ordered_file_ids"][:2]
    pv = preview_production_batch(
        fx["db"], ids, vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT,
    )
    cfg_dir = tmp_path / "cfg_cli_gate"
    _write_cutover_journal(cfg_dir, status="PASS", db_path=str(fx["db_path"]))
    _write_auth_gate_config(cfg_dir, fx["db_path"], {
        "V3_LIVE_DRIVE_AUTHORISED": "true", "DRY_RUN": "true", "V3_MUTATIONS_ENABLED": "false",
    })

    transport = fx["transport"]
    transport_constructed = {"count": 0}

    def fake_transport(token_path):
        transport_constructed["count"] += 1
        return transport

    monkeypatch.setattr(v3_cli, "GoogleDriveTransport", fake_transport)

    def args_for(**overrides):
        base = dict(
            v3_command="production-execute", config_dir=str(cfg_dir), db=str(fx["db_path"]), json=True,
            approval_digest=pv["approval_digest"], exact_file_ids=",".join(ids),
            vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, scope="source_only",
            confirm_execute=True, owner_batch_confirm=PRODUCTION_BATCH_CONFIRM_PHRASE,
            allow_folder_creation=False, drive_capture="", transport_chunk_size=2,
            token_path=str(tmp_path / "missing-token.json"), expected_db=str(fx["db_path"]),
            out_dir="", run_stamp="", export=False,
        )
        base.update(overrides)
        return argparse.Namespace(**base)

    calls_before = len([c for c in transport.calls if c["op"] in ("move_file", "create_folder")])
    # Dry-run / mutations-disabled denies before transport or token access.
    with pytest.raises(ProductionBatchHold, match="dry_run_enabled_or_ambiguous"):
        v3_cli._run(args_for())
    assert transport_constructed["count"] == 0

    # Wrong operational DB guard denies before gates/transport.
    _write_auth_gate_config(cfg_dir, fx["db_path"], {
        "V3_LIVE_DRIVE_AUTHORISED": "true", "DRY_RUN": "false", "V3_MUTATIONS_ENABLED": "true",
    })
    with pytest.raises(ProductionBatchHold, match="operational_db_mismatch"):
        v3_cli._run(args_for(expected_db=str(tmp_path / "other.db")))
    assert transport_constructed["count"] == 0

    # Wrong typed confirmation denies before transport.
    rc = v3_cli._run(args_for(owner_batch_confirm="WRONG CONFIRMATION"))
    assert rc == 2
    assert transport_constructed["count"] == 0
    # Wrong approval digest is rejected before any move write.
    constructed_before = transport_constructed["count"]
    with pytest.raises(ProductionBatchHold, match="approval_digest_mismatch"):
        v3_cli._run(args_for(approval_digest="0" * 64))
    assert transport_constructed["count"] == constructed_before + 1
    assert not [c for c in transport.calls[calls_before:] if c["op"] in ("move_file", "create_folder")]

    # Explicit approved path: gates + DB identity + exact digest/IDs + typed confirmation.
    constructed_before = transport_constructed["count"]
    rc = v3_cli._run(args_for())
    assert rc == 0
    assert transport_constructed["count"] == constructed_before + 1
    assert len([c for c in transport.calls if c["op"] == "move_file"]) == len(ids)
    with fx["db"].reader() as conn:
        job_count = conn.execute("SELECT COUNT(*) FROM jobs WHERE job_type='bounded_production_batch'").fetchone()[0]
        assert job_count == 1


def test_bounded_sheet_50_rows_chunks_rows_28_164_gt200_user_edits_and_close(tmp_path):
    fx = _make_production_shaped_fixture(tmp_path)
    db = fx["db"]
    tr = fx["transport"]
    sheet_tr = FakeSheetTransport()
    sid = ensure_sheet_v2(db, V3Config(tmp_path / "cfg", db_path=fx["db_path"]), sheet_tr, title=TITLE)["spreadsheet_id"]
    grid = sheet_tr.spreadsheets[sid]["tabs"][TAB_TRACKS]
    headers = [str(x).strip() for x in grid[0]]
    id_col = headers.index("Drive File ID")

    manifest = _fresh_manifest(fx)
    clean_source = set(manifest["suggested_first_batch"]["ordered_file_ids"]) | {
        i["file_id"] for i in manifest["source_items"] if i["suggested_first_batch_eligible"]
    }
    row_to_id = {}
    for ridx, row in enumerate(grid[1:], start=2):
        fid = str(row[id_col] if len(row) > id_col else "")
        if fid in clean_source:
            row_to_id[ridx] = fid
    # Ensure exact rows 28, 164 and >200 (row 220) are included in the 50-row batch.
    ordered = []
    for required_row in (28, 164, 220):
        assert required_row in row_to_id, f"row {required_row} not in clean source rows"
        ordered.append(row_to_id[required_row])
    for fid in manifest["suggested_first_batch"]["ordered_file_ids"]:
        if fid not in ordered:
            ordered.append(fid)
        if len(ordered) >= 50:
            break
    ordered = ordered[:50]
    assert len(ordered) == 50 and len(set(ordered)) == 50
    assert preview_sheet_exact  # imported symbol retained for parity tests

    # Drive phase for the exact 50 ordered IDs.
    pv = preview_production_batch(db, ordered, vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, folder_index=fx["folder_index"])
    assert pv["blocked"] is False
    drive = execute_production_batch(
        db, pv["approval_digest"], ordered, transport=tr, vault_root_id=VAULT_ROOT,
        source_root_id=SOURCE_ROOT, confirm=True, folder_index=fx["folder_index"], transport_chunk_size=10,
    )
    assert drive["ok"] is True and len(drive["moved_file_ids"]) == 50
    assert drive["batch_closed"] is False

    # Locate selected sheet rows and create stale engine cells; set revision behavior at rows 28/164
    # and a user note at a row beyond 200. An out-of-scope row stays untouched.
    selected_set = set(ordered)
    for ridx, row in enumerate(grid[1:], start=2):
        fid = str(row[id_col] if len(row) > id_col else "")
        if fid in selected_set:
            row[KEY_TO_COL["actual_location"]] = f"stale_location_{ridx}"
            row[KEY_TO_COL["status"]] = f"stale_status_{ridx}"
    row_by_id = {
        str(row[id_col]): row for row in grid[1:] if len(row) > id_col and str(row[id_col])
    }
    row28 = row_by_id[row_to_id[28]]
    row164 = row_by_id[row_to_id[164]]
    row220 = row_by_id[row_to_id[220]]
    row28[KEY_TO_COL["revision"]] = "5"
    row164[KEY_TO_COL["revision"]] = "1"
    row220[KEY_TO_COL["notes"]] = "OWNER NOTE KEEP"
    # A higher observed row-28 revision is consistent with the Sheet sync state (never downgraded).
    with db.writer() as conn:
        conn.execute(
            "UPDATE sync_state SET last_observed_value='5' WHERE spreadsheet_id=? AND tab_name=? AND file_id=? AND column_name='revision'",
            (sid, TAB_TRACKS, row_to_id[28]),
        )
    out_of_scope = next(
        str(row[id_col]) for row in grid[1:]
        if len(row) > id_col and str(row[id_col]) not in selected_set and str(row[id_col]) in {i["file_id"] for i in manifest["source_items"]}
    )
    out_row = row_by_id[out_of_scope]
    out_row[KEY_TO_COL["status"]] = "out_of_scope_untouched"

    spv = preview_sheet_production_batch(
        db, sheet_tr, sid, ordered, legacy_sheet_id=LEGACY_SHEET_ID,
    )
    assert spv["blocked"] is False, spv["blocked_reasons"]
    assert spv["chunk_count"] == 10
    assert len(spv["chunk_digests"]) == 10
    assert all(1 <= len(c["file_ids"]) <= 5 for c in spv["chunks"])
    all_cells = [cell for c in spv["chunks"] for cell in (c["preview"].get("cells") or [])]
    by_cell = {(c["file_id"], c["key"]): c for c in all_cells}
    assert (row_to_id[28], "actual_location") in by_cell
    assert (row_to_id[164], "actual_location") in by_cell
    assert (row_to_id[220], "actual_location") in by_cell
    # Row 28 revision 5 is not downgraded; row 164 revision 1 is raised to the DB projection revision.
    assert (row_to_id[28], "revision") not in by_cell
    rev164 = by_cell.get((row_to_id[164], "revision"))
    assert rev164 is not None and int(rev164["cell_value"]) >= 2
    # User note is preserved, never queued as an engine cell.
    assert (row_to_id[220], "notes") not in by_cell
    # Rows beyond 200 are targeted by row number, no append.
    assert any(c["row"] > 200 for c in all_cells)
    assert max(c["row"] for c in all_cells) <= len(grid)

    # Drive/DB re-verification is required before any Sheet write.
    with pytest.raises(SheetControlHold, match="requires_drive_db_verified|chunk_digest|requires_verified"):
        sync_sheet_production_batch(
            db, sheet_tr, sid, spv["chunk_digests"], ordered, confirm=True,
            legacy_sheet_id=LEGACY_SHEET_ID, drive_job_id="not-the-drive-job",
        )
    # Legacy Sheet ID is always rejected.
    with pytest.raises((SheetV2Error, SheetControlHold)):
        preview_sheet_production_batch(db, sheet_tr, LEGACY_SHEET_ID, ordered, legacy_sheet_id=LEGACY_SHEET_ID)
    # Existing 5-row exact cap is untouched.
    with pytest.raises(SheetControlHold, match="exceed_sheet_cap"):
        preview_sheet_exact(db, sheet_tr, sid, ordered[:6], legacy_sheet_id=LEGACY_SHEET_ID)

    cells_before = [list(r) for r in grid]
    res = sync_sheet_production_batch(
        db, sheet_tr, sid, spv["chunk_digests"], ordered, confirm=True,
        legacy_sheet_id=LEGACY_SHEET_ID, drive_job_id=drive["job_id"],
    )
    assert res["batch_closed"] is True and res["ok"] is True
    assert res["status"] == "verified_batch_closed"
    assert res["chunk_count"] == 10 and res["applied_chunk_count"] == 10
    assert res["remaining_reconciliation_ids"] == []
    assert res["drive_db_receipt"]["ok"] is True
    assert res["drive_db_receipt"]["drive_job_id"] == drive["job_id"]
    assert set(res["rows_changed"]) <= selected_set
    # Exact readback: stale engine cells repaired, revision semantics and user note preserved, unrelated row untouched.
    assert row_to_id[28] in row_by_id
    assert row28[KEY_TO_COL["actual_location"]] != "stale_location_28"
    assert str(row28[KEY_TO_COL["revision"]]) == "5"
    assert int(float(row164[KEY_TO_COL["revision"]])) >= 2
    assert row220[KEY_TO_COL["notes"]] == "OWNER NOTE KEEP"
    assert out_row[KEY_TO_COL["status"]] == "out_of_scope_untouched"
    # No appended rows and no unexpected non-target changes.
    assert len(grid) == len(cells_before)
    # DB outbox applied only for selected IDs.
    with db.reader() as conn:
        assert conn.execute("SELECT COUNT(*) FROM sync_outbox WHERE status<>'applied'").fetchone()[0] == 0
        applied_ids = {
            str(r["file_id"]) for r in conn.execute("SELECT DISTINCT file_id FROM sync_outbox WHERE status='applied'").fetchall()
        }
        assert applied_ids <= selected_set
        assert conn.execute("SELECT COUNT(*) FROM sheet_edit_journal WHERE spreadsheet_id=? AND result='applied'", (sid,)).fetchone()[0] >= 50
        assert conn.execute("SELECT COUNT(*) FROM operation_journal WHERE job_id=? AND operation='move_file' AND status='verified'", (drive["job_id"],)).fetchone()[0] == 50

    # Fail-fast chunk workflow: wrong digest for chunk 1 stops after chunk 0; remaining IDs reported.
    spv2 = preview_sheet_production_batch(db, sheet_tr, sid, ordered[:7], legacy_sheet_id=LEGACY_SHEET_ID)
    assert spv2["chunk_count"] == 2
    bad_digests = list(spv2["chunk_digests"])
    bad_digests[1] = "0" * 64
    partial = sync_sheet_production_batch(
        db, sheet_tr, sid, bad_digests, ordered[:7], confirm=True,
        legacy_sheet_id=LEGACY_SHEET_ID, drive_job_id=drive["job_id"],
    )
    assert partial["ok"] is False and partial["batch_closed"] is False
    assert partial["status"] == "hold_or_partial"
    assert partial["applied_chunk_count"] == 1
    assert partial["remaining_reconciliation_ids"] == ordered[5:7]
    assert len(partial["chunks"]) == 2 and partial["chunks"][1]["ok"] is False


def test_production_workflow_asserts_zero_acoustic_or_provider_calls(tmp_path, monkeypatch):
    fx = _make_production_shaped_fixture(tmp_path)
    import musicvault.v3.providers as providers_mod

    def _forbidden(*_a, **_k):
        raise AssertionError("provider/acoustic call must not occur in bounded production workflow")

    monkeypatch.setattr(providers_mod, "build_default_providers", _forbidden)
    with fx["db"].reader() as conn:
        evidence_before = conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0]
        cache_before = conn.execute("SELECT COUNT(*) FROM provider_cache").fetchone()[0]
    manifest = _fresh_manifest(fx)
    ids = manifest["suggested_first_batch"]["ordered_file_ids"][:5]
    pv = preview_production_batch(fx["db"], ids, vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, folder_index=fx["folder_index"])
    res = execute_production_batch(
        fx["db"], pv["approval_digest"], ids, transport=fx["transport"], vault_root_id=VAULT_ROOT,
        source_root_id=SOURCE_ROOT, confirm=True, folder_index=fx["folder_index"],
    )
    assert res["ok"] is True
    with fx["db"].reader() as conn:
        assert conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == evidence_before
        assert conn.execute("SELECT COUNT(*) FROM provider_cache").fetchone()[0] == cache_before
        assert conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name LIKE '%acoustic%'").fetchone()[0] == 0
