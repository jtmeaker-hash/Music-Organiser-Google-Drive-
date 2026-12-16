"""Focused operational safety tests for V3 staging re-sync and organisation gates."""
from __future__ import annotations

import json

import pytest

from musicvault.v3.config import V3Config
from musicvault.v3.migrate import migrate_legacy
from musicvault.v3.organise import (
    OrganisationHold,
    SimulatedDriveTransport,
    execute_organisation,
    persist_plan,
    plan_organisation,
    rollback_organisation,
)
from musicvault.v3.schema import V3Database, set_manual_lock
from musicvault.v3.sheet_v2 import (
    COLUMNS,
    HEADERS,
    KEY_TO_COL,
    ORGANISATION_HEADERS,
    TAB_ORGANISATION,
    TAB_REVIEW,
    TAB_TRACKS,
    TITLE,
    FakeSheetTransport,
    SheetV2Hold,
    ensure_sheet_v2,
    enqueue_projection_diff,
    flush_outbox,
    sync_user_edits,
)
from v3_helpers import LEGACY_SHEET_ID, make_legacy_db


def _setup(tmp_path):
    legacy = make_legacy_db(tmp_path / "legacy.db")
    target = tmp_path / "v3.db"
    cfg = V3Config(tmp_path / "cfg", db_path=target)
    migrate_legacy(legacy, target, archive_dir=tmp_path / "archive", config=cfg)
    db = V3Database(target, initialize=False)
    plan = plan_organisation(db, vault_root_id="vault-root", source_root_id="src-root")
    persist_plan(db, plan)
    return legacy, target, cfg, db


def _row(ss, file_id):
    for idx, row in enumerate(ss["tabs"][TAB_TRACKS]):
        if str(row[0] if row else "") == file_id:
            return idx, row
    raise AssertionError(f"row not found: {file_id}")


def _org_row(ss, file_id):
    for idx, row in enumerate(ss["tabs"][TAB_ORGANISATION]):
        if str(row[0] if row else "") == file_id:
            return idx, row
    raise AssertionError(f"organisation row not found: {file_id}")


def test_staging_resync_preserves_user_edits_updates_plan_state_and_is_idempotent(tmp_path):
    legacy, target, cfg, db = _setup(tmp_path)
    tr = FakeSheetTransport()
    created = ensure_sheet_v2(db, cfg, tr, title=TITLE)
    assert created["status"] == "completed"
    sid = created["spreadsheet_id"]
    assert sid != LEGACY_SHEET_ID

    # Simulate drift: engine-owned plan/state cells are stale, while a user edits a
    # user-editable field.  sync_state is cleared to match the final candidate state.
    ss = tr.spreadsheets[sid]
    ridx, row = _row(ss, "f6")
    row[KEY_TO_COL["projected_route"]] = ""
    row[KEY_TO_COL["notes"]] = "owner private note"
    orow_idx, orow = _org_row(ss, "f6")
    orow[3] = "Old/Path"
    orow[5] = "held"
    orow[7] = "2020-01-01T00:00:00Z"
    with db.writer() as c:
        c.execute("DELETE FROM sync_state WHERE spreadsheet_id=?", (sid,))

    res = ensure_sheet_v2(db, cfg, tr, title=TITLE)
    assert res["status"] == "completed" and res["created"] is False and res["resumed"] is True
    rs = res["resync"]
    assert rs["parity_ok"] is True and rs["readback_ok"] is True
    assert rs["tracks_engine_cells_applied"] >= 1
    assert rs["organisation_cells_applied"] >= 3
    assert rs["editable_user_cells_preserved"] > 0
    assert rs["editable_cells_changed_by_resync"] == 0
    assert all(v["diffs"] == 0 for v in rs["supporting_tab_diffs"].values())

    # User-editable field remains intact; engine-owned plan/state matches DB.
    ridx2, row2 = _row(ss, "f6")
    assert str(row2[KEY_TO_COL["notes"]]) == "owner private note"
    assert str(row2[KEY_TO_COL["projected_route"]]) != ""
    orow2 = ss["tabs"][TAB_ORGANISATION][orow_idx]
    with db.reader() as c:
        org = dict(c.execute("SELECT * FROM organisation_state WHERE file_id='f6'").fetchone())
        state_count = c.execute(
            "SELECT COUNT(*) FROM sync_state WHERE spreadsheet_id=? AND tab_name=?", (sid, TAB_TRACKS)
        ).fetchone()[0]
    assert str(orow2[2]) == str(org["desired_subgenre"])
    assert str(orow2[3]) == str(org["desired_path"])
    assert str(orow2[5]) == str(org["physical_status"])
    assert state_count == 6 * len(HEADERS)

    # Second re-sync is a true no-op: no writes, no remaining diffs.
    updates_before = len(tr.value_updates)
    res2 = ensure_sheet_v2(db, cfg, tr, title=TITLE)
    assert res2["status"] == "completed"
    rs2 = res2["resync"]
    assert rs2["tracks_engine_cells_applied"] == 0
    assert rs2["organisation_cells_applied"] == 0
    assert rs2["tracks_engine_cells_remaining"] == 0
    assert rs2["organisation_cells_remaining"] == 0
    assert len(tr.value_updates) == updates_before


def test_resync_holds_on_duplicate_exact_id_row_without_writes(tmp_path):
    _legacy, _target, cfg, db = _setup(tmp_path)
    tr = FakeSheetTransport()
    sid = ensure_sheet_v2(db, cfg, tr, title=TITLE)["spreadsheet_id"]
    grid = tr.spreadsheets[sid]["tabs"][TAB_TRACKS]
    dup = list(grid[1])
    grid.append(dup)
    before = len(tr.value_updates)
    with pytest.raises(SheetV2Hold, match="duplicate_drive_id_in_sheet"):
        ensure_sheet_v2(db, cfg, tr, title=TITLE)
    assert len(tr.value_updates) == before


def test_resync_refuses_legacy_sheet_id(tmp_path):
    _legacy, _target, cfg, db = _setup(tmp_path)
    cfg.set("V3_SHEET_ID", LEGACY_SHEET_ID, save=True)
    tr = FakeSheetTransport()
    with pytest.raises(SheetV2Hold):
        ensure_sheet_v2(db, cfg, tr, title=TITLE)
    assert not tr.create_calls


def test_planner_executor_parity_stale_plan_and_stale_parent_preconditions(tmp_path):
    _legacy, _target, cfg, db = _setup(tmp_path)
    plan = plan_organisation(db, vault_root_id="vault-root", source_root_id="src-root")
    digest = plan["plan_digest"]
    # A changed manual classification changes the plan digest; the old digest is refused.
    with db.writer() as c:
        set_manual_lock(c, "f6", "genre", "Hardcore", note="owner change")
        from musicvault.v3.resolver import resolve_file
        resolve_file(c, "f6", persist=True)
    tr = SimulatedDriveTransport(vault_root_id="vault-root", source_root_id="src-root")
    tr.add_folder("src-parent", "Src", "src-root")
    for fid in ("f1", "f2", "f3", "f4", "f6"):
        tr.add_file(fid, fid + ".flac", "src-parent")
    with pytest.raises(OrganisationHold, match="plan_digest_mismatch"):
        execute_organisation(db, digest, transport=tr, vault_root_id="vault-root", source_root_id="src-root", confirm=True)
    # Fresh plan: move a planned file on the transport so its parent precondition is stale.
    fresh = plan_organisation(db, vault_root_id="vault-root", source_root_id="src-root")
    planned = [i for i in fresh["items"] if i["status"] == "planned"]
    assert planned
    tr.add_folder("elsewhere", "Elsewhere", "src-root")
    tr.files[planned[0]["file_id"]]["parent_id"] = "elsewhere"
    res = execute_organisation(db, fresh["plan_digest"], transport=tr, vault_root_id="vault-root", source_root_id="src-root", confirm=True)
    assert res["status"] == "held" and res["held"] >= 1
    held_ids = {h["file_id"] for h in res["held_items"]}
    assert planned[0]["file_id"] in held_ids
    with db.reader() as c:
        journals = [dict(r) for r in c.execute(
            "SELECT * FROM operation_journal WHERE file_id=? AND status='held'", (planned[0]["file_id"],)
        ).fetchall()]
        assert journals and any("stale_parent_precondition" in j["detail_json"] for j in journals)


def test_organisation_folder_duplicate_collision_holds_without_moves(tmp_path):
    _legacy, _target, cfg, db = _setup(tmp_path)
    plan = plan_organisation(db, vault_root_id="vault-root", source_root_id="src-root")
    planned = [i for i in plan["items"] if i["status"] == "planned"]
    assert planned
    top = planned[0]["desired_path"].split("/")[0]
    tr = SimulatedDriveTransport(vault_root_id="vault-root", source_root_id="src-root")
    tr.add_folder("src-parent", "Src", "src-root")
    tr.add_folder("dup-a", top, "vault-root")
    tr.add_folder("dup-b", top, "vault-root")
    for fid in ("f1", "f2", "f3", "f4", "f6"):
        tr.add_file(fid, fid + ".flac", "src-parent")
    res = execute_organisation(db, plan["plan_digest"], transport=tr, vault_root_id="vault-root", source_root_id="src-root", confirm=True)
    assert res["status"] == "held" and res["moved"] == 0 and res["held"] >= 1
    assert not [c for c in tr.calls if c["op"] == "move_file"]


def _seed_target_folders(tr, items):
    for idx, item in enumerate(items):
        parent = tr.vault_root_id
        for depth, segment in enumerate(str(item["desired_path"]).split("/")):
            matches = [
                f for f in tr.folders.values()
                if f.get("parent_id") == parent and f.get("name") == segment
            ]
            if matches:
                parent = str(matches[0]["id"])
            else:
                fid = f"target-{idx}-{depth}-{segment.replace(' ', '-').replace('&', 'and')}"
                tr.add_folder(fid, segment, parent)
                parent = fid


def _planned_fixture(tmp_path):
    _legacy, _target, cfg, db = _setup(tmp_path)
    plan = plan_organisation(db, vault_root_id="vault-root", source_root_id="src-root", include_verified=True)
    planned = sorted(
        [i for i in plan["items"] if i["status"] == "planned" and not i["blockers"]],
        key=lambda x: str(x["file_id"]),
    )
    assert len(planned) >= 3
    tr = SimulatedDriveTransport(vault_root_id="vault-root", source_root_id="src-root")
    tr.add_folder("src-parent", "Src", "src-root")
    for item in planned:
        tr.add_file(item["file_id"], item.get("file_name") or (item["file_id"] + ".flac"), "src-parent")
    return cfg, db, plan, planned, tr


def test_canary_execution_exact_ids_cap_fail_closed_and_rollback(tmp_path):
    _cfg, db, plan, planned, tr = _planned_fixture(tmp_path)
    _seed_target_folders(tr, planned)
    digest = plan["plan_digest"]
    selected = [planned[0]["file_id"], planned[1]["file_id"]]
    for bad_ids, match in (
        ([selected[0], selected[0]], "canary_file_ids_duplicate"),
        ([planned[0]["file_id"], planned[1]["file_id"], planned[2]["file_id"], "extra"], "canary_cap_exceeded"),
        (["not-a-real-id"], "canary_file_ids_not_runnable"),
    ):
        with pytest.raises(OrganisationHold, match=match):
            execute_organisation(db, digest, transport=tr, vault_root_id="vault-root", source_root_id="src-root",
                                 confirm=True, canary_file_ids=bad_ids)
    assert not [c for c in tr.calls if c["op"] == "move_file"]
    res = execute_organisation(db, digest, transport=tr, vault_root_id="vault-root", source_root_id="src-root",
                               confirm=True, canary_file_ids=selected)
    assert res["status"] == "completed" and res["moved"] == 2
    assert sorted(m["file_id"] for m in res["moved_items"]) == sorted(selected)
    assert sorted(res["canary_file_ids"]) == sorted(selected)
    for item in planned:
        if item["file_id"] in selected:
            continue
        assert tr.files[item["file_id"]]["parent_id"] == "src-parent"
        assert not any(c["op"] == "move_file" and c["file_id"] == item["file_id"] for c in tr.calls)
    rb = rollback_organisation(db, res["rollback_manifest_id"], transport=tr, confirm=True)
    assert rb["status"] == "rolled_back"
    assert all(tr.files[fid]["parent_id"] == "src-parent" for fid in selected)


def test_canary_fail_fast_keeps_rollback_manifest_and_refuses_folder_creation(tmp_path):
    _cfg, db, plan, planned, tr = _planned_fixture(tmp_path)
    _seed_target_folders(tr, planned)
    digest = plan["plan_digest"]
    selected = [planned[0]["file_id"], planned[1]["file_id"], planned[2]["file_id"]]
    tr.add_folder("elsewhere", "Elsewhere", "src-root")
    tr.files[selected[1]]["parent_id"] = "elsewhere"
    with pytest.raises(OrganisationHold, match="canary_stopped"):
        execute_organisation(db, digest, transport=tr, vault_root_id="vault-root", source_root_id="src-root",
                             confirm=True, canary_file_ids=selected)
    moved_calls = [c for c in tr.calls if c["op"] == "move_file"]
    assert [c["file_id"] for c in moved_calls] == [selected[0]]
    assert tr.files[selected[2]]["parent_id"] == "src-parent"
    with db.reader() as c:
        manifests = [dict(r) for r in c.execute("SELECT * FROM rollback_manifests").fetchall()]
        assert len(manifests) == 1 and manifests[0]["status"] == "applied"
        manifest = json.loads(manifests[0]["manifest_json"])
        assert [m["file_id"] for m in manifest["moved_files"]] == [selected[0]]
        assert c.execute("SELECT COUNT(*) FROM operation_journal WHERE file_id=? AND status='verified'", (selected[0],)).fetchone()[0] == 1
        held = [dict(r) for r in c.execute("SELECT * FROM operation_journal WHERE file_id=? AND status='held'", (selected[1],)).fetchall()]
        assert held and "stale_parent_precondition" in held[0]["detail_json"]
    # A fresh canary must refuse to create a missing target folder.
    (tmp_path / "second").mkdir()
    _legacy2, _target2, _cfg2, db2 = _setup(tmp_path / "second")
    plan2 = plan_organisation(db2, vault_root_id="vault-root", source_root_id="src-root", include_verified=True)
    item2 = sorted([i for i in plan2["items"] if i["status"] == "planned" and not i["blockers"]], key=lambda x: str(x["file_id"]))[0]
    tr2 = SimulatedDriveTransport(vault_root_id="vault-root", source_root_id="src-root")
    tr2.add_folder("src-parent", "Src", "src-root")
    tr2.add_file(item2["file_id"], item2.get("file_name") or "x.flac", "src-parent")
    with pytest.raises(OrganisationHold, match="canary_stopped"):
        execute_organisation(db2, plan2["plan_digest"], transport=tr2, vault_root_id="vault-root", source_root_id="src-root",
                             confirm=True, canary_file_ids=[item2["file_id"]])
    assert not [c for c in tr2.calls if c["op"] in ("move_file", "create_folder")]


def test_sheet_canary_exact_ids_scope_hold_and_reversible_user_field(tmp_path):
    _legacy, _target, cfg, db = _setup(tmp_path)
    tr = FakeSheetTransport()
    sid = ensure_sheet_v2(db, cfg, tr, title=TITLE)["spreadsheet_id"]
    cfg.set("V3_SHEET_ID", sid, save=True)
    ss = tr.spreadsheets[sid]
    _ridx, row = _row(ss, "f2")
    _ridx6, row6 = _row(ss, "f6")
    row[KEY_TO_COL["notes"]] = "canary note"
    row6[KEY_TO_COL["notes"]] = "unrelated edit"
    with pytest.raises(SheetV2Hold, match="canary_sheet_scope_violation"):
        sync_user_edits(db, tr, sid, exact_file_ids=["f2"])
    with db.reader() as c:
        assert c.execute("SELECT COUNT(*) FROM user_track_fields WHERE file_id='f2'").fetchone()[0] == 0
    row6[KEY_TO_COL["notes"]] = ""
    res = sync_user_edits(db, tr, sid, exact_file_ids=["f2"])
    assert res["applied"] == 1 and [c["file_id"] for c in res["commands"]] == ["f2"]
    with db.reader() as c:
        assert c.execute("SELECT notes FROM user_track_fields WHERE file_id='f2'").fetchone()[0] == "canary note"
        assert c.execute("SELECT COUNT(*) FROM user_track_fields WHERE file_id='f6'").fetchone()[0] == 0
    row[KEY_TO_COL["notes"]] = ""
    res2 = sync_user_edits(db, tr, sid, exact_file_ids=["f2"])
    assert res2["applied"] == 1
    with db.reader() as c:
        assert c.execute("SELECT notes FROM user_track_fields WHERE file_id='f2'").fetchone()[0] == ""
    with pytest.raises(SheetV2Hold, match="canary_cap_exceeded"):
        sync_user_edits(db, tr, sid, exact_file_ids=[f"id{i}" for i in range(6)])
    with pytest.raises(SheetV2Hold, match="canary_file_ids_duplicate"):
        sync_user_edits(db, tr, sid, exact_file_ids=["f2", "f2"])
    with pytest.raises(SheetV2Hold, match="canary_sheet_ids_missing"):
        sync_user_edits(db, tr, sid, exact_file_ids=["no-such-id"])


def test_sheet_outbox_transient_write_failure_recovers_with_single_journal_entry(tmp_path):
    _legacy, _target, cfg, db = _setup(tmp_path)
    tr = FakeSheetTransport()
    sid = ensure_sheet_v2(db, cfg, tr, title=TITLE)["spreadsheet_id"]
    with db.writer() as c:
        c.execute("UPDATE files SET embedded_title=? WHERE file_id='f6'", ("=HYPERLINK(\"http://evil\")",))
    enq = enqueue_projection_diff(db, tr, sid)
    assert enq["enqueued"] >= 1
    tr.fail_writes = 1
    res = flush_outbox(db, tr, sid, max_attempts=3)
    assert res["applied"] >= 1
    ridx, row = _row(tr.spreadsheets[sid], "f6")
    cell = str(row[KEY_TO_COL["title"]])
    assert cell.startswith("'") and not cell.startswith("=")
    with db.reader() as c:
        applied = c.execute(
            "SELECT COUNT(*) FROM sheet_edit_journal WHERE row_file_id='f6' AND column_name='title' AND result='applied'"
        ).fetchone()[0]
        pending = c.execute(
            "SELECT COUNT(*) FROM sync_outbox WHERE target_spreadsheet_id=? AND status='pending'", (sid,)
        ).fetchone()[0]
    assert applied == 1 and pending == 0
