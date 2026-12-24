"""Focused offline regression tests for MusicVault V3.0.3.3 path reconciliation hotfix."""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from musicvault.v3 import cli as v3_cli
from musicvault.v3.config import V3Config
from musicvault.v3.organise import SimulatedDriveTransport
from musicvault.v3.production_batch import (
    PATH_REPAIR_CONFIRM_PHRASE,
    ProductionBatchHold,
    apply_production_path_repair,
    execute_production_batch,
    preview_production_batch,
    preview_production_path_repair,
)
from musicvault.v3.service import V3Service
from musicvault.v3.sheet_v2 import build_projection_rows
from test_v3032_bounded_production import (
    SOURCE_ROOT,
    VAULT_ROOT,
    _fresh_manifest,
    _make_production_shaped_fixture,
    _write_auth_gate_config,
    _write_cutover_journal,
)

JOB_ID = "synthetic-batch01-job"
REPAIR_PHRASE = PATH_REPAIR_CONFIRM_PHRASE


def _ident(fx):
    return {
        "db_path": str(fx["db_path"]),
        "schema_id": "musicvault_v3_clean_foundation",
        "schema_version": "300",
        "db_uuid": "test-db-uuid",
    }


def _repair_kwargs(info):
    return {
        "job_id": info["job_id"],
        "manifest_id": info["manifest_id"],
        "approval_digest": info["approval_digest"],
        "plan_digest": info["plan_digest"],
        "expected_job_id": info["job_id"],
        "expected_manifest_id": info["manifest_id"],
        "expected_approval_digest": info["approval_digest"],
        "expected_plan_digest": info["plan_digest"],
    }


def _setup_repair_fixture(tmp_path: Path):
    fx = _make_production_shaped_fixture(tmp_path)
    manifest = _fresh_manifest(fx)
    ids = manifest["suggested_first_batch"]["ordered_file_ids"]
    assert len(ids) == 50
    pv = preview_production_batch(
        fx["db"], ids, vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT,
        folder_index=fx["folder_index"],
    )
    res = execute_production_batch(
        fx["db"], pv["approval_digest"], ids, transport=fx["transport"],
        vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, confirm=True,
        folder_index=fx["folder_index"], transport_chunk_size=10, job_id=JOB_ID,
    )
    assert res["ok"] is True and res["moved"] == 50
    # Recreate the exact live v3.0.3.2 defect: folder-only observed_path while receipt/journal are full.
    with fx["db"].writer() as conn:
        for fid in ids:
            conn.execute(
                "UPDATE organisation_state SET observed_path=desired_path WHERE file_id=?", (fid,)
            )
    info = {
        "job_id": res["job_id"],
        "manifest_id": res["rollback_manifest_id"],
        "approval_digest": pv["approval_digest"],
        "plan_digest": pv["plan_digest"],
        "ids": ids,
        "items": {i["file_id"]: i for i in pv["items"]},
    }
    return fx, info


def _snapshot_unrelated(db, target_ids):
    marks = ",".join("?" for _ in target_ids)
    with db.reader() as conn:
        snap = {}
        for table in (
            "files", "field_decisions", "manual_locks", "metadata_conflicts", "file_locations",
            "jobs", "job_items", "rollback_manifests", "sync_outbox", "sheet_edit_journal",
            "evidence", "provider_cache", "user_track_fields",
        ):
            snap[table] = [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()]
        snap["org_other"] = [
            tuple(r) for r in conn.execute(
                f"SELECT * FROM organisation_state WHERE file_id NOT IN ({marks}) ORDER BY file_id",
                tuple(target_ids),
            ).fetchall()
        ]
        snap["journal_historical"] = [
            tuple(r) for r in conn.execute(
                "SELECT * FROM operation_journal WHERE operation<>'path_repair' ORDER BY journal_id"
            ).fetchall()
        ]
    return snap


def test_execute_persists_full_path_and_projection_k_vs_v(tmp_path):
    fx = _make_production_shaped_fixture(tmp_path)
    manifest = _fresh_manifest(fx)
    nested = next(
        i for i in manifest["source_items"]
        if i["suggested_first_batch_eligible"]
        and i["folder_plan"]["action"] == "reuse_existing"
        and "/" in i["desired_path"]
    )
    nested_id = nested["file_id"]
    punct_name = "Drum & Bass - Example Track (Test Remix) [feat. Sample].flac"
    with fx["db"].writer() as conn:
        conn.execute("UPDATE files SET file_name=? WHERE file_id=?", (punct_name, nested_id))
    fx["transport"].files[nested_id]["name"] = punct_name
    manifest = _fresh_manifest(fx)
    ordered = [nested_id] + [
        fid for fid in manifest["suggested_first_batch"]["ordered_file_ids"] if fid != nested_id
    ][:49]
    assert len(ordered) == 50 and len(set(ordered)) == 50
    pv = preview_production_batch(
        fx["db"], ordered, vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT,
        folder_index=fx["folder_index"],
    )
    assert pv["blocked"] is False
    item_by_id = {i["file_id"]: i for i in pv["items"]}
    assert item_by_id[nested_id]["file_name"] == punct_name
    assert item_by_id[nested_id]["target_folder_path"].count("/") >= 1
    assert item_by_id[nested_id]["after_path"] == f"{item_by_id[nested_id]['target_folder_path']}/{punct_name}"

    before_moves = len([c for c in fx["transport"].calls if c["op"] == "move_file"])
    res = execute_production_batch(
        fx["db"], pv["approval_digest"], ordered, transport=fx["transport"],
        vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, confirm=True,
        folder_index=fx["folder_index"], transport_chunk_size=50,
    )
    assert res["status"] == "drive_verified_sheet_pending" and res["ok"] is True
    assert len([c for c in fx["transport"].calls if c["op"] == "move_file"]) == before_moves + 50
    rows = {r.file_id: r for r in build_projection_rows(fx["db"])}
    with fx["db"].reader() as conn:
        for fid in ordered:
            item = item_by_id[fid]
            expected_full = f"{item['target_folder_path']}/{item['file_name']}"
            org = conn.execute(
                "SELECT observed_path, observed_parent_id, physical_status FROM organisation_state WHERE file_id=?",
                (fid,),
            ).fetchone()
            assert org["observed_path"] == expected_full
            assert org["observed_path"].rsplit("/", 1)[-1] == item["file_name"]
            assert org["observed_parent_id"] == item["expected_observed_parent_id"] or org["physical_status"] == "verified"
            jrow = conn.execute(
                "SELECT after_path, status FROM operation_journal WHERE job_id=? AND file_id=? AND operation='move_file'",
                (res["job_id"], fid),
            ).fetchone()
            assert jrow["status"] == "verified" and jrow["after_path"] == expected_full
            loc = conn.execute(
                "SELECT role, root_id, parent_id, path_json FROM file_locations WHERE file_id=? AND lower(role)='vault'",
                (fid,),
            ).fetchone()
            assert loc["root_id"] == VAULT_ROOT
            assert json.loads(loc["path_json"]) == expected_full.split("/")
            assert rows[fid].values["actual_location"] == expected_full
            assert rows[fid].values["projected_route"] == item["target_folder_path"]
            assert "/" not in rows[fid].values["projected_route"].rsplit("/", 1)[-1] or not rows[fid].values["projected_route"].endswith(item["file_name"])
            assert rows[fid].values["projected_route"] != expected_full
    assert rows[nested_id].values["actual_location"].endswith("/" + punct_name)
    assert rows[nested_id].values["projected_route"].count("/") >= 1


def test_execute_live_readback_parent_and_filename_mismatch_hold(tmp_path):
    fx = _make_production_shaped_fixture(tmp_path)
    manifest = _fresh_manifest(fx)
    ids = manifest["suggested_first_batch"]["ordered_file_ids"][:3]
    pv = preview_production_batch(
        fx["db"], ids, vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT,
        folder_index=fx["folder_index"],
    )
    digest = pv["approval_digest"]
    tr = fx["transport"]

    # Live filename changes before write -> rejected in preflight with zero move calls.
    fid_bad_name = ids[1]
    original_name = tr.files[fid_bad_name]["name"]
    tr.files[fid_bad_name]["name"] = "unexpected-rename.flac"
    calls_before = len(tr.calls)
    with pytest.raises(ProductionBatchHold, match="stale_filename_precondition"):
        execute_production_batch(
            fx["db"], digest, ids, transport=tr, vault_root_id=VAULT_ROOT,
            source_root_id=SOURCE_ROOT, confirm=True, folder_index=fx["folder_index"],
        )
    assert not [c for c in tr.calls[calls_before:] if c["op"] in ("move_file", "create_folder")]
    tr.files[fid_bad_name]["name"] = original_name

    class BadParentReadback(SimulatedDriveTransport):
        def move_file(self, file_id, new_parent_id):
            res = super().move_file(file_id, new_parent_id)
            self.files[file_id]["parent_id"] = "wrong-parent-after-move"
            return res

    class BadNameReadback(SimulatedDriveTransport):
        def move_file(self, file_id, new_parent_id):
            res = super().move_file(file_id, new_parent_id)
            self.files[file_id]["name"] = "renamed-on-drive.flac"
            return res

    def clone(cls):
        t = cls(vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT)
        t.folders = {k: dict(v) for k, v in tr.folders.items()}
        t.files = {k: dict(v) for k, v in tr.files.items()}
        return t

    pv0 = preview_production_batch(
        fx["db"], [ids[0]], vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT,
        folder_index=fx["folder_index"],
    )
    res_parent = execute_production_batch(
        fx["db"], pv0["approval_digest"], [ids[0]], transport=clone(BadParentReadback),
        vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, confirm=True,
        folder_index=fx["folder_index"],
    )
    assert res_parent["status"] == "partial_hold" and res_parent["ok"] is False
    assert res_parent["moved"] == 0
    assert "readback_parent_mismatch" in res_parent["held_items"][0]["reason"]

    pv2 = preview_production_batch(
        fx["db"], [ids[2]], vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT,
        folder_index=fx["folder_index"],
    )
    res_name = execute_production_batch(
        fx["db"], pv2["approval_digest"], [ids[2]], transport=clone(BadNameReadback),
        vault_root_id=VAULT_ROOT, source_root_id=SOURCE_ROOT, confirm=True,
        folder_index=fx["folder_index"],
    )
    assert res_name["status"] == "partial_hold" and res_name["ok"] is False
    assert res_name["moved"] == 0
    assert "readback_filename_mismatch" in res_name["held_items"][0]["reason"]

    with fx["db"].reader() as conn:
        for fid in (ids[0], ids[2]):
            org = conn.execute(
                "SELECT observed_path, physical_status FROM organisation_state WHERE file_id=?", (fid,)
            ).fetchone()
            assert org["physical_status"] != "verified"
            assert org["observed_path"] == "Unsorted/" + fx["file_names"][fid]


def test_repair_preview_exact_50_and_rejections(tmp_path):
    fx, info = _setup_repair_fixture(tmp_path)
    kw = _repair_kwargs(info)
    ident = _ident(fx)
    ids = info["ids"]

    with fx["db"].reader() as conn:
        org_before = [tuple(r) for r in conn.execute("SELECT * FROM organisation_state ORDER BY file_id").fetchall()]

    pv = preview_production_path_repair(fx["db"], transport=None, db_identity=ident, **kw)
    assert pv["schema"] == "v3033_path_repair_1"
    assert pv["mode"] == "read_only_repair_preview_no_mutation"
    assert pv["item_count"] == 50 and pv["change_count"] == 50 and pv["no_op"] is False
    assert pv["blocked"] is False and pv["blockers"] == []
    assert pv["live_verified"] is False
    assert pv["live_verification"]["performed"] is False
    assert "NOT BEEN VERIFIED" in pv["live_verification"]["note"]
    assert pv["apply_ready"] is False
    assert pv["ordered_file_ids"] == ids and len(set(ids)) == 50
    assert len(pv["repair_digest"]) == 64
    for item in pv["items"]:
        assert item["old_observed_path"] == item["desired_parent"]
        assert item["new_observed_path"] == f"{item['desired_parent']}/{item['file_name']}"
        assert item["new_observed_path"] != item["old_observed_path"]
        assert item["status"] == "repair_required" and item["change_required"] is True
        assert item["current_revision"] == 2 and item["new_revision"] == 3
        assert item["filename_matches"] is True
        assert item["journal"]["status"] == "verified"
        assert item["journal"]["after_path"] == item["new_observed_path"]
        assert item["file_locations"]["vault_matches_expected"] is True
        assert item["file_locations"]["source_stale_diagnostic"] is True
        assert item["live"]["performed"] is False
    assert pv["stale_source_membership_diagnostics"]["count"] == 50
    assert pv["metadata_effects"]["organisation_state_rows_updated"] == 50
    assert pv["metadata_effects"]["drive_changes"] == 0
    assert pv["metadata_effects"]["sheet_changes"] == 0
    assert pv["metadata_effects"]["field_decisions_changed"] == 0
    assert pv["metadata_effects"]["manual_locks_changed"] == 0
    assert pv["metadata_effects"]["historical_journal_rows_modified"] == 0
    assert pv["revision_effects"]["rows_to_increment"] == ids
    assert pv["revision_effects"]["current_revisions"] == {"2": 50}
    assert pv["revision_effects"]["resulting_revisions"] == {"3": 50}
    assert all("Drive" in g or "Sheet" in g or "no " in g for g in pv["untouched_guarantees"])

    with fx["db"].reader() as conn:
        org_after = [tuple(r) for r in conn.execute("SELECT * FROM organisation_state ORDER BY file_id").fetchall()]
    assert org_after == org_before

    pv_live = preview_production_path_repair(fx["db"], transport=fx["transport"], db_identity=ident, **kw)
    assert pv_live["live_verified"] is True and pv_live["apply_ready"] is True
    assert pv_live["blocked"] is False
    assert pv_live["repair_digest"] == pv["repair_digest"]
    assert all(i["live"]["verified"] for i in pv_live["items"])

    # Wrong job / manifest / approval / plan identity is rejected.
    for override in ("job_id", "manifest_id", "approval_digest", "plan_digest"):
        bad_kw = dict(kw)
        bad_kw[override] = "wrong-value"
        bad = preview_production_path_repair(fx["db"], transport=fx["transport"], db_identity=ident, **bad_kw)
        assert bad["blocked"] is True and bad["blockers"]
        assert bad["live_verified"] is False

    tr = fx["transport"]
    fid0 = ids[0]
    orig_parent = tr.files[fid0]["parent_id"]
    tr.files[fid0]["parent_id"] = "some-other-parent"
    bad_parent = preview_production_path_repair(fx["db"], transport=tr, db_identity=ident, **kw)
    assert bad_parent["blocked"] is True
    assert any("live_parent_mismatch" in b for b in bad_parent["blockers"])
    assert bad_parent["live_verified"] is False
    tr.files[fid0]["parent_id"] = orig_parent

    orig_name = tr.files[fid0]["name"]
    tr.files[fid0]["name"] = "wrong-tail.flac"
    bad_name = preview_production_path_repair(fx["db"], transport=tr, db_identity=ident, **kw)
    assert bad_name["blocked"] is True
    assert any("live_filename_mismatch" in b for b in bad_name["blockers"])
    tr.files[fid0]["name"] = orig_name

    # Unexpected/stale observed_path holds instead of blind overwrite.
    with fx["db"].writer() as conn:
        conn.execute(
            "UPDATE organisation_state SET observed_path='Unexpected/Other.flac' WHERE file_id=?", (fid0,)
        )
    stale = preview_production_path_repair(fx["db"], transport=tr, db_identity=ident, **kw)
    assert stale["blocked"] is True
    assert any("unexpected_observed_path" in b for b in stale["blockers"])
    with fx["db"].writer() as conn:
        conn.execute(
            "UPDATE organisation_state SET observed_path=desired_path WHERE file_id=?", (fid0,)
        )

    # Apply rejections before any write/backup.
    b1 = tmp_path / "never-created-1.sqlite"
    with pytest.raises(ProductionBatchHold, match="explicit_confirmation"):
        apply_production_path_repair(
            fx["db"], pv["repair_digest"], ids, transport=tr, backup_path=b1,
            confirm=False, owner_confirm="", db_identity=ident, **kw,
        )
    with pytest.raises(ProductionBatchHold, match="explicit_confirmation"):
        apply_production_path_repair(
            fx["db"], pv["repair_digest"], ids, transport=tr, backup_path=b1,
            confirm=True, owner_confirm="wrong", db_identity=ident, **kw,
        )
    with pytest.raises(ProductionBatchHold, match="repair_digest_mismatch"):
        apply_production_path_repair(
            fx["db"], "0" * 64, ids, transport=tr, backup_path=b1,
            confirm=True, owner_confirm=REPAIR_PHRASE, db_identity=ident, **kw,
        )
    with pytest.raises(ProductionBatchHold, match="repair_exact_50_ids_required"):
        apply_production_path_repair(
            fx["db"], pv["repair_digest"], ids[:49], transport=tr, backup_path=b1,
            confirm=True, owner_confirm=REPAIR_PHRASE, db_identity=ident, **kw,
        )
    with pytest.raises(ProductionBatchHold, match="exact_file_ids_mismatch_manifest_order"):
        apply_production_path_repair(
            fx["db"], pv["repair_digest"], list(reversed(ids)), transport=tr, backup_path=b1,
            confirm=True, owner_confirm=REPAIR_PHRASE, db_identity=ident, **kw,
        )
    tr.files[fid0]["parent_id"] = "some-other-parent"
    with pytest.raises(ProductionBatchHold, match="repair_blocked"):
        apply_production_path_repair(
            fx["db"], pv["repair_digest"], ids, transport=tr, backup_path=b1,
            confirm=True, owner_confirm=REPAIR_PHRASE, db_identity=ident, **kw,
        )
    tr.files[fid0]["parent_id"] = orig_parent
    tr.files[fid0]["name"] = "wrong-tail.flac"
    with pytest.raises(ProductionBatchHold, match="repair_blocked"):
        apply_production_path_repair(
            fx["db"], pv["repair_digest"], ids, transport=tr, backup_path=b1,
            confirm=True, owner_confirm=REPAIR_PHRASE, db_identity=ident, **kw,
        )
    tr.files[fid0]["name"] = orig_name
    assert not b1.exists()
    with fx["db"].reader() as conn:
        org_after_reject = [tuple(r) for r in conn.execute("SELECT * FROM organisation_state ORDER BY file_id").fetchall()]
        assert conn.execute("SELECT COUNT(*) FROM operation_journal WHERE operation='path_repair'").fetchone()[0] == 0
    assert org_after_reject == org_before


def test_repair_apply_50_atomic_backup_no_unrelated_change_and_idempotence(tmp_path, monkeypatch):
    fx, info = _setup_repair_fixture(tmp_path)
    kw = _repair_kwargs(info)
    ident = _ident(fx)
    ids = info["ids"]
    import musicvault.v3.providers as providers_mod

    def _forbidden(*_a, **_k):
        raise AssertionError("provider/acoustic call must not occur in path repair")

    monkeypatch.setattr(providers_mod, "build_default_providers", _forbidden)

    pv = preview_production_path_repair(fx["db"], transport=fx["transport"], db_identity=ident, **kw)
    assert pv["live_verified"] is True and pv["blocked"] is False
    digest = pv["repair_digest"]
    snapshot_before = _snapshot_unrelated(fx["db"], ids)
    item_by_id = {i["file_id"]: i for i in pv["items"]}
    with fx["db"].reader() as conn:
        evidence_before = conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0]
        cache_before = conn.execute("SELECT COUNT(*) FROM provider_cache").fetchone()[0]
        org_cols_before = {
            str(r["file_id"]): dict(r) for r in conn.execute(
                "SELECT file_id, desired_parent, desired_subgenre, desired_path, observed_parent_id, "
                "physical_status, classification_provenance_json, plan_digest FROM organisation_state "
                "WHERE file_id IN (%s)" % ",".join("?" for _ in ids),
                tuple(ids),
            ).fetchall()
        }

    backup_path = tmp_path / "batch01_pre_repair_backup.sqlite"
    res = apply_production_path_repair(
        fx["db"], digest, ids, transport=fx["transport"], backup_path=backup_path,
        confirm=True, owner_confirm=REPAIR_PHRASE, db_identity=ident, **kw,
    )
    assert res["status"] == "completed_path_repair" and res["ok"] is True and res["no_op"] is False
    assert res["changed"] == 50 and res["live_verified"] is True
    assert res["journal_rows_inserted"] == 50 and res["journal_operation"] == "path_repair"
    assert res["verified_after"]["checked"] == 50 and res["verified_after"]["observed_path_matches"] == 50
    assert res["db_integrity"] == {"integrity_check": "ok", "foreign_key_check": "ok"}
    assert res["metadata_effects"]["drive_changes"] == 0 and res["metadata_effects"]["sheet_changes"] == 0
    assert res["metadata_effects"]["field_decisions_changed"] == 0
    assert res["metadata_effects"]["historical_journal_rows_modified"] == 0
    backup = res["backup"]
    assert Path(backup["backup_path"]).resolve() == backup_path.resolve()
    assert backup_path.exists() and backup["integrity_check"] == "ok"
    assert backup["size"] == backup_path.stat().st_size
    assert backup["sha256"] == hashlib.sha256(backup_path.read_bytes()).hexdigest()
    assert Path(str(backup_path) + ".manifest.json").exists()

    with fx["db"].reader() as conn:
        for item in pv["items"]:
            fid = item["file_id"]
            org = dict(conn.execute("SELECT * FROM organisation_state WHERE file_id=?", (fid,)).fetchone())
            assert org["observed_path"] == item["new_observed_path"]
            assert org["revision"] == 3
            assert org["observed_parent_id"] == item["expected_parent_id"]
            assert org["physical_status"] == "verified"
            for col, val in org_cols_before[fid].items():
                assert org[col] == val
            move_rows = conn.execute(
                "SELECT * FROM operation_journal WHERE job_id=? AND file_id=? AND operation='move_file'",
                (info["job_id"], fid),
            ).fetchall()
            assert len(move_rows) == 1 and move_rows[0]["status"] == "verified"
            assert move_rows[0]["after_path"] == item["new_observed_path"]
        repairs = [dict(r) for r in conn.execute(
            "SELECT * FROM operation_journal WHERE job_id=? AND operation='path_repair' ORDER BY journal_id",
            (info["job_id"],),
        ).fetchall()]
        assert len(repairs) == 50
        assert {r["file_id"] for r in repairs} == set(ids)
        for row in repairs:
            item = item_by_id[row["file_id"]]
            assert row["before_path"] == item["old_buggy_folder_path"]
            assert row["after_path"] == item["new_observed_path"]
            assert row["before_parent_id"] == item["expected_parent_id"] == row["after_parent_id"]
            assert row["status"] == "verified"
            detail = json.loads(row["detail_json"])
            assert detail["repair_digest"] == digest
            assert detail["approval_digest"] == info["approval_digest"]
            assert detail["backup_path"] == backup["backup_path"]
            assert detail["backup_sha256"] == backup["sha256"]
            assert detail["live_readback_verified"] is True
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == evidence_before
        assert conn.execute("SELECT COUNT(*) FROM provider_cache").fetchone()[0] == cache_before
        assert conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name LIKE '%acoustic%'"
        ).fetchone()[0] == 0
        repair_journal_ids = {r["journal_id"] for r in repairs}
    assert _snapshot_unrelated(fx["db"], ids) == snapshot_before

    bconn = sqlite3.connect(backup_path)
    bconn.row_factory = sqlite3.Row
    try:
        assert bconn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        for item in pv["items"]:
            row = bconn.execute(
                "SELECT observed_path FROM organisation_state WHERE file_id=?", (item["file_id"],)
            ).fetchone()
            assert row["observed_path"] == item["old_buggy_folder_path"]
        assert bconn.execute("SELECT COUNT(*) FROM operation_journal WHERE operation='path_repair'").fetchone()[0] == 0
    finally:
        bconn.close()

    # Rerun is a true no-op with the same approved digest.
    pv_after = preview_production_path_repair(fx["db"], transport=fx["transport"], db_identity=ident, **kw)
    assert pv_after["no_op"] is True and pv_after["change_count"] == 0
    assert pv_after["repair_digest"] == digest and pv_after["live_verified"] is True
    assert all(i["status"] == "no_op" and i["new_revision"] == 3 for i in pv_after["items"])
    with fx["db"].reader() as conn:
        org_snapshot = [tuple(r) for r in conn.execute("SELECT * FROM organisation_state ORDER BY file_id").fetchall()]
    backup2 = tmp_path / "second_attempt_backup.sqlite"
    res2 = apply_production_path_repair(
        fx["db"], digest, ids, transport=fx["transport"], backup_path=backup2,
        confirm=True, owner_confirm=REPAIR_PHRASE, db_identity=ident, **kw,
    )
    assert res2["status"] == "no_op_already_repaired" and res2["ok"] is True and res2["no_op"] is True
    assert res2["changed"] == 0 and res2["journal_rows_inserted"] == 0
    assert res2["backup"]["created"] is False and not backup2.exists()
    with fx["db"].reader() as conn:
        assert [tuple(r) for r in conn.execute("SELECT * FROM organisation_state ORDER BY file_id").fetchall()] == org_snapshot
        repairs_after = [r["journal_id"] for r in conn.execute(
            "SELECT journal_id FROM operation_journal WHERE operation='path_repair' ORDER BY journal_id"
        ).fetchall()]
    assert repairs_after == sorted(repair_journal_ids)

    # Verified backup restores the pre-repair folder-only state exactly.
    restored = fx["db"].restore(backup_path)
    assert restored["integrity"] == "ok"
    with fx["db"].reader() as conn:
        for item in pv["items"]:
            row = conn.execute(
                "SELECT observed_path FROM organisation_state WHERE file_id=?", (item["file_id"],)
            ).fetchone()
            assert row["observed_path"] == item["old_buggy_folder_path"]
        assert conn.execute("SELECT COUNT(*) FROM operation_journal WHERE operation='path_repair'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM operation_journal WHERE operation='move_file' AND status='verified'").fetchone()[0] == 50


def test_repair_cli_requires_explicit_live_gates_and_approved_identity(tmp_path, monkeypatch):
    fx, info = _setup_repair_fixture(tmp_path)
    ids = info["ids"]
    cfg_dir = tmp_path / "cfg_repair_cli"
    _write_auth_gate_config(cfg_dir, fx["db_path"], {})
    base_args = dict(
        v3_command="production-repair-apply", config_dir=str(cfg_dir), db=str(fx["db_path"]), json=True,
        repair_digest="0" * 64, exact_file_ids=",".join(ids),
        job_id=info["job_id"], manifest_id=info["manifest_id"],
        approval_digest=info["approval_digest"], plan_digest=info["plan_digest"],
        backup_path=str(tmp_path / "never_created_repair_cli.sqlite"), confirm_apply=True,
        owner_repair_confirm=REPAIR_PHRASE, token_path=str(tmp_path / "missing-token.json"),
        expected_db=str(fx["db_path"]), out_dir="", run_stamp="", export=False,
    )
    transport_constructs = {"count": 0}

    def fake_transport(token_path):
        transport_constructs["count"] += 1
        return fx["transport"]

    monkeypatch.setattr(v3_cli, "GoogleDriveTransport", fake_transport)

    # Missing live authorization fails before transport/token access.
    with pytest.raises(ProductionBatchHold, match="live_drive_not_authorised"):
        v3_cli._run(argparse.Namespace(**base_args))
    assert transport_constructs["count"] == 0

    # Live authorization true but dry-run/mutations-disabled still denies write.
    _write_auth_gate_config(cfg_dir, fx["db_path"], {
        "V3_LIVE_DRIVE_AUTHORISED": "true", "DRY_RUN": "true", "V3_MUTATIONS_ENABLED": "false",
    })
    _write_cutover_journal(cfg_dir, status="PASS", db_path=str(fx["db_path"]))
    with pytest.raises(ProductionBatchHold, match="dry_run_enabled_or_ambiguous"):
        v3_cli._run(argparse.Namespace(**base_args))
    assert transport_constructs["count"] == 0

    # All gates on, but wrong typed confirmation returns HOLD before transport.
    _write_auth_gate_config(cfg_dir, fx["db_path"], {
        "V3_LIVE_DRIVE_AUTHORISED": "true", "DRY_RUN": "false", "V3_MUTATIONS_ENABLED": "true",
    })
    rc = v3_cli._run(argparse.Namespace(**{**base_args, "owner_repair_confirm": "WRONG"}))
    assert rc == 2 and transport_constructs["count"] == 0

    # Explicit approved path with matching reviewed identity, live preview digest, backup and confirm.
    svc = V3Service(V3Config(config_dir=cfg_dir, db_path=fx["db_path"]))
    cli_identity = dict(svc.identity())
    cli_identity["db_path"] = str(fx["db_path"])
    pv = preview_production_path_repair(
        fx["db"], transport=fx["transport"], db_identity=cli_identity, **_repair_kwargs(info),
    )
    assert pv["live_verified"] is True and pv["blocked"] is False
    backup_path = tmp_path / "repair_cli_backup.sqlite"
    rc = v3_cli._run(argparse.Namespace(**{
        **base_args, "repair_digest": pv["repair_digest"], "backup_path": str(backup_path),
    }))
    assert rc == 0 and transport_constructs["count"] == 1
    assert backup_path.exists()
    with fx["db"].reader() as conn:
        repaired = conn.execute(
            "SELECT COUNT(*) FROM organisation_state WHERE file_id IN (%s) AND revision=3"
            % ",".join("?" for _ in ids), tuple(ids),
        ).fetchone()[0]
        assert repaired == 50
