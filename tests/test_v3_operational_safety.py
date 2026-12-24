"""Focused operational safety tests for V3 staging re-sync and organisation gates."""
from __future__ import annotations

import json
from pathlib import Path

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
from musicvault.v3 import sheet_v2 as sheet_mod
from musicvault.v3.schema import V3Database, add_evidence, set_field_decision, set_manual_lock
from musicvault.v3.service import V3Service, V3ServiceError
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
    sync_sheet_v2,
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
        execute_organisation(db, digest, transport=tr, vault_root_id="vault-root", source_root_id="src-root", confirm=True, allow_full_run=True)
    # Fresh plan: move a planned file on the transport so its parent precondition is stale.
    fresh = plan_organisation(db, vault_root_id="vault-root", source_root_id="src-root")
    planned = [i for i in fresh["items"] if i["status"] == "planned"]
    assert planned
    tr.add_folder("elsewhere", "Elsewhere", "src-root")
    tr.files[planned[0]["file_id"]]["parent_id"] = "elsewhere"
    res = execute_organisation(db, fresh["plan_digest"], transport=tr, vault_root_id="vault-root", source_root_id="src-root", confirm=True, allow_full_run=True)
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
    res = execute_organisation(db, plan["plan_digest"], transport=tr, vault_root_id="vault-root", source_root_id="src-root", confirm=True, allow_full_run=True)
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


def test_sheet_canary_out_of_scope_edit_and_outbox_rejected_before_any_mutation(tmp_path):
    _legacy, _target, cfg, db = _setup(tmp_path)
    tr = FakeSheetTransport()
    sid = ensure_sheet_v2(db, cfg, tr, title=TITLE)["spreadsheet_id"]
    cfg.set("V3_SHEET_ID", sid, save=True)
    ss = tr.spreadsheets[sid]
    _ridx6, row6 = _row(ss, "f6")
    row6[KEY_TO_COL["notes"]] = "unrelated edit"
    updates_before = len(tr.value_updates)
    with db.reader() as c:
        journal_before = c.execute("SELECT COUNT(*) FROM sheet_edit_journal").fetchone()[0]
        user_before = c.execute("SELECT COUNT(*) FROM user_track_fields").fetchone()[0]
    with pytest.raises(SheetV2Hold, match="canary_sheet_scope_violation"):
        sync_sheet_v2(db, cfg, tr, exact_file_ids=["f2"])
    assert len(tr.value_updates) == updates_before
    assert str(row6[KEY_TO_COL["notes"]]) == "unrelated edit"
    with db.reader() as c:
        assert c.execute("SELECT COUNT(*) FROM sheet_edit_journal").fetchone()[0] == journal_before
        assert c.execute("SELECT COUNT(*) FROM user_track_fields").fetchone()[0] == user_before
        assert c.execute("SELECT COUNT(*) FROM sync_outbox").fetchone()[0] == 0
    row6[KEY_TO_COL["notes"]] = ""
    with db.writer() as c:
        c.execute(
            "INSERT INTO sync_outbox(target_spreadsheet_id, tab_name, file_id, field_name, value_json, value_type, "
            "expected_before_json, expected_revision, status, attempts, idempotency_key, created_utc, updated_utc) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sid, TAB_TRACKS, "f6", "title", json.dumps("Blocked"), "string", json.dumps("Route Me"), 0,
             "pending", 0, "test-out-of-scope-outbox", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
        )
    with pytest.raises(SheetV2Hold, match="canary_outbox_scope_violation"):
        sync_sheet_v2(db, cfg, tr, exact_file_ids=["f2"])
    with pytest.raises(SheetV2Hold, match="canary_outbox_scope_violation"):
        flush_outbox(db, tr, sid, exact_file_ids=["f2"])
    assert len(tr.value_updates) == updates_before
    with db.reader() as c:
        out = c.execute("SELECT status, attempts FROM sync_outbox WHERE idempotency_key='test-out-of-scope-outbox'").fetchone()
        assert out["status"] == "pending" and out["attempts"] == 0
        assert c.execute("SELECT COUNT(*) FROM sheet_edit_journal").fetchone()[0] == journal_before
        assert c.execute("SELECT COUNT(*) FROM user_track_fields").fetchone()[0] == user_before


def test_sheet_canary_projection_row_append_rejected_before_any_mutation(tmp_path):
    _legacy, _target, cfg, db = _setup(tmp_path)
    tr = FakeSheetTransport()
    sid = ensure_sheet_v2(db, cfg, tr, title=TITLE)["spreadsheet_id"]
    cfg.set("V3_SHEET_ID", sid, save=True)
    ss = tr.spreadsheets[sid]
    grid = ss["tabs"][TAB_TRACKS]
    ridx, removed = _row(ss, "f2")
    grid.pop(ridx)
    assert str(removed[0]) == "f2"
    updates_before = len(tr.value_updates)
    rows_before = len(grid)
    with db.reader() as c:
        journal_before = c.execute("SELECT COUNT(*) FROM sheet_edit_journal").fetchone()[0]
    with pytest.raises(SheetV2Hold, match="canary_projection_append_refused"):
        enqueue_projection_diff(db, tr, sid, exact_file_ids=["f2"])
    assert len(tr.value_updates) == updates_before
    assert len(grid) == rows_before
    with db.reader() as c:
        assert c.execute("SELECT COUNT(*) FROM sync_outbox").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM sheet_edit_journal").fetchone()[0] == journal_before
    with pytest.raises(SheetV2Hold, match="canary_sheet_ids_missing"):
        sync_sheet_v2(db, cfg, tr, exact_file_ids=["f2"])
    assert len(tr.value_updates) == updates_before
    assert len(grid) == rows_before


def test_sheet_canary_unknown_appended_row_rejected_before_any_mutation(tmp_path):
    _legacy, _target, cfg, db = _setup(tmp_path)
    tr = FakeSheetTransport()
    sid = ensure_sheet_v2(db, cfg, tr, title=TITLE)["spreadsheet_id"]
    cfg.set("V3_SHEET_ID", sid, save=True)
    ss = tr.spreadsheets[sid]
    grid = ss["tabs"][TAB_TRACKS]
    header = [str(x) for x in grid[0]]
    id_col = header.index("Drive File ID")
    notes_col = header.index("User Notes")
    new_row = [""] * len(header)
    new_row[id_col] = "appended-unrelated-id"
    new_row[notes_col] = "out of scope append"
    grid.append(new_row)
    updates_before = len(tr.value_updates)
    rows_before = len(grid)
    with db.reader() as c:
        journal_before = c.execute("SELECT COUNT(*) FROM sheet_edit_journal").fetchone()[0]
        user_before = c.execute("SELECT COUNT(*) FROM user_track_fields").fetchone()[0]
    with pytest.raises(SheetV2Hold, match="canary_sheet_unknown_rows"):
        sync_sheet_v2(db, cfg, tr, exact_file_ids=["f2"])
    assert len(tr.value_updates) == updates_before
    assert len(grid) == rows_before
    assert str(grid[-1][notes_col]) == "out of scope append"
    with db.reader() as c:
        assert c.execute("SELECT COUNT(*) FROM sync_outbox").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM user_track_fields").fetchone()[0] == user_before
        assert c.execute("SELECT COUNT(*) FROM sheet_edit_journal").fetchone()[0] == journal_before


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


def _tracks_header_and_id_col(grid):
    for idx, row in enumerate(grid):
        cells = [str(x) for x in row]
        if "Drive File ID" in cells and "User Notes" in cells:
            return idx, cells, cells.index("Drive File ID")
    raise AssertionError("Tracks header row not found")


def test_sheet_sync_resolves_header_offset_and_reordered_columns_by_exact_id(tmp_path):
    _legacy, _target, cfg, db = _setup(tmp_path)
    tr = FakeSheetTransport()
    sid = ensure_sheet_v2(db, cfg, tr, title=TITLE)["spreadsheet_id"]
    cfg.set("V3_SHEET_ID", sid, save=True)
    grid = tr.spreadsheets[sid]["tabs"][TAB_TRACKS]
    header = [str(x) for x in grid[0]]
    data = [list(r) for r in grid[1:]]
    # Two rows above the header plus reversed column order.
    new_header = list(reversed(header))
    new_data = [list(reversed(r)) for r in data]
    grid[:] = [[""] * len(new_header), ["Music Vault staging"] + [""] * (len(new_header) - 1), new_header] + new_data
    header_idx, header_cells, id_col = _tracks_header_and_id_col(grid)
    assert header_idx == 2
    notes_col = header_cells.index("User Notes")
    title_col = header_cells.index("Title")
    target_row = next(r for r in grid[header_idx + 1:] if str(r[id_col]) == "f2")
    target_row[notes_col] = "offset note"

    res = sync_user_edits(db, tr, sid, exact_file_ids=["f2"])
    assert res["applied"] == 1
    with db.reader() as c:
        assert c.execute("SELECT notes FROM user_track_fields WHERE file_id='f2'").fetchone()[0] == "offset note"
        assert c.execute("SELECT COUNT(*) FROM user_track_fields WHERE file_id!='f2'").fetchone()[0] == 0

    with db.writer() as c:
        c.execute("UPDATE files SET embedded_title='Offset Title' WHERE file_id='f2'")
    enq = enqueue_projection_diff(db, tr, sid, exact_file_ids=["f2"])
    assert enq["enqueued"] >= 1
    fl = flush_outbox(db, tr, sid, exact_file_ids=["f2"])
    assert fl["applied"] >= 1 and fl["failed"] == 0
    target_row2 = next(r for r in grid[header_idx + 1:] if str(r[id_col]) == "f2")
    assert str(target_row2[title_col]) == "Offset Title"
    assert sum(1 for r in grid[header_idx + 1:] if str(r[title_col]) == "Offset Title") == 1

    # Existing-sheet resync also resolves the offset/reordered layout.
    with db.writer() as c:
        c.execute("UPDATE files SET embedded_title='Living Fast' WHERE file_id='f2'")
    resync = ensure_sheet_v2(db, cfg, tr, title=TITLE)
    assert resync["status"] == "completed"
    assert resync["resync"]["parity_ok"] is True
    target_row3 = next(r for r in grid[header_idx + 1:] if str(r[id_col]) == "f2")
    assert str(target_row3[title_col]) == "Living Fast"


def test_sheet_sync_resolves_reordered_rows_by_exact_id(tmp_path):
    _legacy, _target, cfg, db = _setup(tmp_path)
    tr = FakeSheetTransport()
    sid = ensure_sheet_v2(db, cfg, tr, title=TITLE)["spreadsheet_id"]
    cfg.set("V3_SHEET_ID", sid, save=True)
    grid = tr.spreadsheets[sid]["tabs"][TAB_TRACKS]
    header = [str(x) for x in grid[0]]
    data = [list(r) for r in grid[1:]]
    grid[:] = [header] + list(reversed(data))
    id_col = header.index("Drive File ID")
    notes_col = header.index("User Notes")
    title_col = header.index("Title")
    target_row = next(r for r in grid[1:] if str(r[id_col]) == "f2")
    target_row[notes_col] = "reordered note"

    res = sync_user_edits(db, tr, sid, exact_file_ids=["f2"])
    assert res["applied"] == 1
    with db.reader() as c:
        assert c.execute("SELECT notes FROM user_track_fields WHERE file_id='f2'").fetchone()[0] == "reordered note"
        assert c.execute("SELECT COUNT(*) FROM user_track_fields WHERE file_id!='f2'").fetchone()[0] == 0

    with db.writer() as c:
        c.execute("UPDATE files SET embedded_title='Reordered Title' WHERE file_id='f2'")
    enqueue_projection_diff(db, tr, sid, exact_file_ids=["f2"])
    fl = flush_outbox(db, tr, sid, exact_file_ids=["f2"])
    assert fl["applied"] >= 1 and fl["failed"] == 0
    target_row2 = next(r for r in grid[1:] if str(r[id_col]) == "f2")
    assert str(target_row2[title_col]) == "Reordered Title"
    assert sum(1 for r in grid[1:] if str(r[title_col]) == "Reordered Title") == 1


def test_sheet_projection_canary_reads_full_tab_beyond_row_200(tmp_path):
    _legacy, _target, cfg, db = _setup(tmp_path)
    tr = FakeSheetTransport()
    sid = ensure_sheet_v2(db, cfg, tr, title=TITLE)["spreadsheet_id"]
    cfg.set("V3_SHEET_ID", sid, save=True)
    grid = tr.spreadsheets[sid]["tabs"][TAB_TRACKS]
    header = list(grid[0])
    id_col = header.index("Drive File ID")
    title_col = header.index("Title")
    rows = [list(r) for r in grid[1:]]
    f2_row = next(r for r in rows if str(r[id_col]) == "f2")
    guard_rows = [next(r for r in rows if str(r[id_col]) == fid) for fid in ("f1", "f3", "f4")]
    new_grid = [[""] * len(header) for _ in range(205)]
    new_grid[0] = header
    # Place unrelated real rows at 201..203 and the canary row f2 at row 205.
    for idx, row in zip((200, 201, 202), guard_rows):
        new_grid[idx] = row
    new_grid[204] = f2_row
    grid[:] = new_grid

    with db.writer() as c:
        c.execute("UPDATE files SET embedded_title='Beyond 200 Title' WHERE file_id='f2'")
    writers_before = len(tr.value_updates)
    enq = enqueue_projection_diff(db, tr, sid, exact_file_ids=["f2"])
    assert enq["appended_rows"] == 0
    assert enq["enqueued"] >= 1
    assert len(tr.value_updates) == writers_before
    assert str(grid[200][id_col]) == "f1" and str(grid[201][id_col]) == "f3"
    assert str(grid[202][id_col]) == "f4"
    assert str(grid[204][id_col]) == "f2"

    fl = flush_outbox(db, tr, sid, exact_file_ids=["f2"])
    assert fl["applied"] >= 1 and fl["failed"] == 0
    assert str(grid[204][title_col]) == "Beyond 200 Title"
    assert str(grid[200][id_col]) == "f1" and str(grid[201][id_col]) == "f3"
    assert str(grid[202][id_col]) == "f4"
    assert sum(1 for r in grid if str(r[id_col]) == "f2") == 1


def test_sheet_write_refuses_incorrect_file_id_immediately_before_write(tmp_path):
    _legacy, _target, cfg, db = _setup(tmp_path)
    tr = FakeSheetTransport()
    sid = ensure_sheet_v2(db, cfg, tr, title=TITLE)["spreadsheet_id"]
    cfg.set("V3_SHEET_ID", sid, save=True)
    with db.writer() as c:
        c.execute("UPDATE files SET embedded_title='Blocked Title' WHERE file_id='f2'")
    enqueue_projection_diff(db, tr, sid, exact_file_ids=["f2"])
    grid = tr.spreadsheets[sid]["tabs"][TAB_TRACKS]
    header = [str(x) for x in grid[0]]
    id_col = header.index("Drive File ID")
    ridx = next(i + 1 for i, r in enumerate(grid) if str(r[id_col]) == "f2")
    orig_get_values = tr.get_values

    def tampered_get_values(spreadsheet_id, ranges):
        res = orig_get_values(spreadsheet_id, ranges)
        for rng in ranges:
            if rng == f"'{TAB_TRACKS}'!A{ridx}:Z{ridx}":
                rows = res.get(rng) or []
                if rows:
                    rows[0] = list(rows[0])
                    rows[0][id_col] = "wrong-file-id"
                    res[rng] = rows
        return res

    tr.get_values = tampered_get_values
    before_updates = len(tr.value_updates)
    fl = flush_outbox(db, tr, sid, exact_file_ids=["f2"], max_attempts=1)
    assert fl["applied"] == 0
    assert len(tr.value_updates) == before_updates
    with db.reader() as c:
        statuses = [r[0] for r in c.execute("SELECT status FROM sync_outbox WHERE file_id='f2'").fetchall()]
    assert "applied" not in statuses


def test_sheet_lock_edit_refuses_incorrect_file_id_before_db_write(tmp_path):
    _legacy, _target, cfg, db = _setup(tmp_path)
    tr = FakeSheetTransport()
    sid = ensure_sheet_v2(db, cfg, tr, title=TITLE)["spreadsheet_id"]
    grid = tr.spreadsheets[sid]["tabs"][TAB_TRACKS]
    header = [str(x) for x in grid[0]]
    id_col = header.index("Drive File ID")
    lock_col = header.index("Genre Lock")
    genre_col = header.index("Genre")
    ridx = next(i + 1 for i, r in enumerate(grid) if str(r[id_col]) == "f2")
    row = grid[ridx - 1]
    row[genre_col] = "Hardstyle"
    row[lock_col] = "LOCKED"
    orig_get_values = tr.get_values

    def tampered_get_values(spreadsheet_id, ranges):
        res = orig_get_values(spreadsheet_id, ranges)
        for rng in ranges:
            if rng == f"'{TAB_TRACKS}'!A{ridx}:Z{ridx}":
                rows = res.get(rng) or []
                if rows:
                    rows[0] = list(rows[0])
                    rows[0][id_col] = "wrong-file-id"
                    res[rng] = rows
        return res

    tr.get_values = tampered_get_values
    res = sync_user_edits(db, tr, sid, exact_file_ids=["f2"])
    assert res["applied"] == 0
    assert any("row_id_cas_mismatch" in str(c.get("reason")) for c in res["conflicts"])
    with db.reader() as c:
        assert c.execute("SELECT COUNT(*) FROM manual_locks WHERE file_id='f2'").fetchone()[0] == 0


SIX_LOCK_PAIRS = [
    ("f2", "genre"), ("f2", "subgenre"), ("f6", "genre"),
    ("f6", "subgenre"), ("f6", "bpm"), ("f6", "key"),
]


def _scope_snapshot(db):
    tables = ("manual_locks", "field_decisions", "decision_history", "sheet_edit_journal",
              "sync_state", "sync_outbox", "metadata_conflicts")
    with db.reader() as conn:
        return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall()] for t in tables}


def _six_lock_fixture(tmp_path, transport=None):
    _legacy, target, cfg, db = _setup(tmp_path)
    tr = transport or FakeSheetTransport()
    sid = ensure_sheet_v2(db, cfg, tr, title=TITLE)["spreadsheet_id"]
    cfg.set("V3_SHEET_ID", sid, save=True)
    cfg.set("V3_EXPORT_ROOT", str(tmp_path / "exports"), save=True)
    for fid, field in SIX_LOCK_PAIRS:
        _ridx, row = _row(tr.spreadsheets[sid], fid)
        row[KEY_TO_COL[f"{field}_lock"]] = "LOCKED"
    return target, cfg, db, tr, sid


def test_blank_lock_six_batch_survives_reopen_suggestions_export_and_replay(tmp_path):
    target, cfg, db, tr, sid = _six_lock_fixture(tmp_path)
    with db.reader() as c:
        journal_before = c.execute("SELECT COUNT(*) FROM sheet_edit_journal").fetchone()[0]
        history_before = c.execute("SELECT COUNT(*) FROM decision_history").fetchone()[0]
    res = sync_user_edits(db, tr, sid, exact_file_ids=["f2", "f6"])
    assert res["conflict_count"] == 0 and res["applied"] == 6
    locked = {(c["file_id"], c["field"]): c["value"] for c in res["commands"] if c["action"] == "set_lock"}
    assert set(locked) == set(SIX_LOCK_PAIRS)
    with db.reader() as c:
        all_locks = {(r["file_id"], r["field_name"]): r["value"] for r in c.execute("SELECT * FROM manual_locks").fetchall()}
        locks = {k: v for k, v in all_locks.items() if k[0] in ("f2", "f6")}
        assert locks == {
            ("f2", "genre"): "Hardstyle", ("f2", "subgenre"): "Rawstyle",
            ("f6", "genre"): "Hardstyle", ("f6", "subgenre"): "", ("f6", "bpm"): "", ("f6", "key"): "",
        }
        assert all_locks[("f5", "bpm")] == "160" and all_locks[("f5", "genre")] == "Hardstyle"
        decisions = {(r["file_id"], r["field_name"]): (r["value"], r["state"], r["revision"])
                     for r in c.execute("SELECT * FROM field_decisions WHERE state='manual' AND file_id IN ('f2','f6')").fetchall()}
        assert len(decisions) == 6
        assert all(v[0] == "" and v[1] == "manual" and v[2] == 2 for k, v in decisions.items() if k[1] in ("subgenre", "bpm", "key") and k[0] == "f6")
        assert c.execute("SELECT COUNT(*) FROM decision_history").fetchone()[0] == history_before + 6
        assert c.execute("SELECT COUNT(*) FROM sheet_edit_journal").fetchone()[0] == journal_before + 6
        assert c.execute("SELECT COUNT(*) FROM sync_outbox").fetchone()[0] == 0
        assert c.execute("SELECT value FROM field_decisions WHERE file_id='f4' AND field_name='genre'").fetchone()[0] == "Techno"

    # Reopen, then try competing automatic suggestions against durable locks.
    db2 = V3Database(target, initialize=False)
    with db2.writer() as c:
        add_evidence(c, file_id="f6", field_name="subgenre", value="Rawstyle", source_kind="test", source_family="test_auto")
        add_evidence(c, file_id="f6", field_name="bpm", value=150, source_kind="test", source_family="test_auto")
        add_evidence(c, file_id="f6", field_name="key", value="11A", source_kind="test", source_family="test_auto")
    svc = V3Service(cfg, db_path=target)
    svc.resolve(file_ids=["f2", "f6"])
    with db2.reader() as c:
        locks_after = {(r["file_id"], r["field_name"]): r["value"] for r in c.execute("SELECT * FROM manual_locks").fetchall()}
        blanks = {(r["file_id"], r["field_name"]): (r["value"], r["state"]) for r in c.execute(
            "SELECT * FROM field_decisions WHERE file_id='f6' AND field_name IN ('subgenre','bpm','key')").fetchall()}
    assert {k: v for k, v in locks_after.items() if k[0] in ("f2", "f6")} == locks
    assert locks_after[("f5", "bpm")] == "160"
    assert blanks == {("f6", "subgenre"): ("", "manual"), ("f6", "bpm"): ("", "manual"), ("f6", "key"): ("", "manual")}
    exp = svc.export_reports(run_stamp="pytest_six_lock_export")
    exp_dir = Path(exp["export_dir"])
    assert exp_dir.is_relative_to(tmp_path)
    assert exp["files"]["dashboard_json"].startswith(str(exp_dir))
    dash = json.loads(Path(exp["files"]["dashboard_json"]).read_text(encoding="utf-8"))
    assert dash["manual_locks"] == 8
    assert Path(exp["files"]["field_coverage_json"]).exists()
    # Unique, command/run/date/time/cohort-encoded filenames and no overwrite on repeat.
    exp2 = svc.export_reports(run_stamp="pytest_six_lock_export")
    assert exp2["files"]["dashboard_json"] != exp["files"]["dashboard_json"]
    assert sorted(p.name for p in exp_dir.glob("dashboard_*_pytest_six_lock_export_*.json")) == sorted([Path(exp["files"]["dashboard_json"]).name, Path(exp2["files"]["dashboard_json"]).name])
    assert Path(exp["files"]["dashboard_json"]).exists() and Path(exp2["files"]["dashboard_json"]).exists()

    # Replay is a true no-op.
    snap_before_replay = _scope_snapshot(db)
    updates_before = len(tr.value_updates)
    replay = sync_user_edits(db, tr, sid, exact_file_ids=["f2", "f6"])
    assert replay["applied"] == 0 and replay["conflict_count"] == 0
    assert _scope_snapshot(db) == snap_before_replay
    assert len(tr.value_updates) == updates_before

    # Deliberate CLEAR unlocks only the requested blank field.
    _ridx, row = _row(tr.spreadsheets[sid], "f6")
    row[KEY_TO_COL["bpm_lock"]] = "CLEAR"
    unlock = sync_user_edits(db, tr, sid, exact_file_ids=["f6"])
    assert unlock["applied"] == 1 and unlock["conflict_count"] == 0
    with db.reader() as c:
        assert c.execute("SELECT COUNT(*) FROM manual_locks").fetchone()[0] == 7
        assert c.execute("SELECT COUNT(*) FROM manual_locks WHERE file_id='f6' AND field_name='bpm'").fetchone()[0] == 0
        dec = c.execute("SELECT value, state FROM field_decisions WHERE file_id='f6' AND field_name='bpm'").fetchone()
        assert dec["value"] == "" and dec["state"] == "missing"
        last = c.execute("SELECT command_type, result FROM sheet_edit_journal ORDER BY journal_id DESC LIMIT 1").fetchone()
        assert last["command_type"] == "clear_manual_lock" and last["result"] == "applied"


def test_blank_lock_service_default_rejects_and_internal_guard_requires_preconditions(tmp_path):
    target, cfg, db, _tr, _sid = _six_lock_fixture(tmp_path)
    svc = V3Service(cfg, db_path=target)
    with pytest.raises(V3ServiceError, match="non-empty"):
        svc.set_lock("f6", "bpm", "")
    with pytest.raises(V3ServiceError, match="non-empty"):
        svc.set_lock("f6", "bpm", "   ", allow_blank=True)
    with pytest.raises(V3ServiceError, match="non-empty"):
        svc._validate_lock_value("bpm", None, allow_blank=True)
    res = svc.set_lock("f6", "bpm", "", allow_blank=True, actor="test", note="guarded absence")
    assert res["value"] == "" and res["state"] == "manual"
    with db.reader() as c:
        assert c.execute("SELECT value FROM manual_locks WHERE file_id='f6' AND field_name='bpm'").fetchone()[0] == ""
    # Non-empty DB authority blocks a blank service lock.
    with db.writer() as c:
        set_field_decision(c, "f6", "subgenre", "Rawstyle", "accepted", "MEDIUM", "test", ["test"])
    with pytest.raises(V3ServiceError, match="blank_lock_requires_truly_empty_decision"):
        svc.set_lock("f6", "subgenre", "", allow_blank=True)
    # Explicit unlock works in isolation.
    cleared = svc.clear_lock("f6", "bpm")
    assert cleared["cleared"] is True
    with db.reader() as c:
        assert c.execute("SELECT COUNT(*) FROM manual_locks WHERE file_id='f6' AND field_name='bpm'").fetchone()[0] == 0


@pytest.mark.parametrize("bad_value", [" ", "   ", 0, "0", None, '=""'])
def test_blank_lock_rejects_non_absent_sheet_values(tmp_path, bad_value):
    _legacy, target, cfg, db = _setup(tmp_path)
    tr = FakeSheetTransport()
    sid = ensure_sheet_v2(db, cfg, tr, title=TITLE)["spreadsheet_id"]
    _ridx, row = _row(tr.spreadsheets[sid], "f6")
    row[KEY_TO_COL["bpm"]] = bad_value
    row[KEY_TO_COL["bpm_lock"]] = "LOCKED"
    snap = _scope_snapshot(db)
    res = sync_user_edits(db, tr, sid, exact_file_ids=["f6"])
    assert res["applied"] == 0 and res["conflict_count"] >= 1
    with db.reader() as c:
        assert c.execute("SELECT COUNT(*) FROM manual_locks WHERE file_id='f6'").fetchone()[0] == 0
    assert _scope_snapshot(db) == snap


class _FormulaEmptyTransport(FakeSheetTransport):
    def __init__(self):
        super().__init__()
        self.formula_targets = {}

    def get_values(self, spreadsheet_id, ranges, *, value_render_option="UNFORMATTED_VALUE"):
        if value_render_option == "FORMULA" and self.formula_targets:
            out = {}
            for rng in ranges:
                matched = False
                for suffix, value in self.formula_targets.items():
                    if rng.endswith(suffix):
                        out[rng] = [[value]]
                        matched = True
                        break
                if not matched:
                    out[rng] = super().get_values(spreadsheet_id, [rng]).get(rng, [])
            return out
        return super().get_values(spreadsheet_id, ranges)


def test_blank_lock_rejects_formula_returning_empty_and_unrelated_conflicts_do_not_block(tmp_path):
    _legacy, target, cfg, db = _setup(tmp_path)
    tr = _FormulaEmptyTransport()
    sid = ensure_sheet_v2(db, cfg, tr, title=TITLE)["spreadsheet_id"]
    ridx, row = _row(tr.spreadsheets[sid], "f6")
    row[KEY_TO_COL["bpm_lock"]] = "LOCKED"
    real_row = ridx + 1
    tr.formula_targets[f"H{real_row}"] = '=""'
    snap = _scope_snapshot(db)
    res = sync_user_edits(db, tr, sid, exact_file_ids=["f6"])
    assert res["applied"] == 0
    assert any("truly_absent_formula_value" in str(c.get("reason")) for c in res["conflicts"])
    assert _scope_snapshot(db) == snap

    # Unrelated unresolved conflict on another file/field must not block this exact blank field.
    (tmp_path / "unrelated").mkdir()
    _legacy2, _target2, cfg2, db2 = _setup(tmp_path / "unrelated")
    tr2 = FakeSheetTransport()
    sid2 = ensure_sheet_v2(db2, cfg2, tr2, title=TITLE)["spreadsheet_id"]
    with db2.writer() as c:
        c.execute(
            "INSERT INTO metadata_conflicts(file_id, field_name, existing_value, incoming_value, existing_source, incoming_source, version, created_utc, resolved, resolution_note) VALUES (?,?,?,?,?,?,?,?,0,?)",
            ("f4", "subgenre", "", "Rawstyle", "v3_db", "test", 1, "2026-01-01T00:00:00Z", "unrelated"),
        )
    _ridx, row2 = _row(tr2.spreadsheets[sid2], "f6")
    row2[KEY_TO_COL["bpm_lock"]] = "LOCKED"
    ok = sync_user_edits(db2, tr2, sid2, exact_file_ids=["f6"])
    assert ok["applied"] == 1 and ok["conflict_count"] == 0
    with db2.reader() as c:
        assert c.execute("SELECT value FROM manual_locks WHERE file_id='f6' AND field_name='bpm'").fetchone()[0] == ""


def test_blank_lock_rejects_conflicting_authority_and_relevant_conflict_atomically(tmp_path):
    _legacy, target, cfg, db = _setup(tmp_path)
    tr = FakeSheetTransport()
    sid = ensure_sheet_v2(db, cfg, tr, title=TITLE)["spreadsheet_id"]
    for fid, field in SIX_LOCK_PAIRS:
        _ridx, row = _row(tr.spreadsheets[sid], fid)
        row[KEY_TO_COL[f"{field}_lock"]] = "LOCKED"
    with db.writer() as c:
        set_field_decision(c, "f6", "bpm", "160", "accepted", "MEDIUM", "test_authority", ["test"])
    snap = _scope_snapshot(db)
    res = sync_user_edits(db, tr, sid, exact_file_ids=["f2", "f6"])
    assert res["applied"] == 0
    assert any("blank_lock_requires_truly_empty_decision" in str(c.get("reason")) for c in res["conflicts"])
    assert _scope_snapshot(db) == snap
    with db.reader() as c:
        assert c.execute("SELECT value FROM field_decisions WHERE file_id='f6' AND field_name='bpm'").fetchone()[0] == "160"

    # Relevant unresolved conflict blocks a blank lock; state conflict blocks too.
    with db.writer() as c:
        c.execute(
            "INSERT INTO metadata_conflicts(file_id, field_name, existing_value, incoming_value, existing_source, incoming_source, version, created_utc, resolved, resolution_note) VALUES (?,?,?,?,?,?,?,?,0,?)",
            ("f6", "subgenre", "", "Rawstyle", "v3_db", "test", 1, "2026-01-01T00:00:00Z", "relevant"),
        )
    _ridx, row = _row(tr.spreadsheets[sid], "f6")
    row[KEY_TO_COL["bpm_lock"]] = ""
    row[KEY_TO_COL["genre_lock"]] = ""
    row[KEY_TO_COL["key_lock"]] = ""
    _ridx2, row2 = _row(tr.spreadsheets[sid], "f2")
    row2[KEY_TO_COL["genre_lock"]] = ""
    row2[KEY_TO_COL["subgenre_lock"]] = ""
    snap2 = _scope_snapshot(db)
    res2 = sync_user_edits(db, tr, sid, exact_file_ids=["f2", "f6"])
    assert res2["applied"] == 0
    assert any("blank_lock_has_unresolved_conflict" in str(c.get("reason")) for c in res2["conflicts"])
    assert _scope_snapshot(db) == snap2


def test_blank_lock_unreadable_incomplete_and_ambiguous_sheet_reads_hold(tmp_path):
    _legacy, target, cfg, db = _setup(tmp_path)
    tr = FakeSheetTransport()
    sid = ensure_sheet_v2(db, cfg, tr, title=TITLE)["spreadsheet_id"]
    orig_get = tr.get_values
    # Unreadable read.
    tr.get_values = lambda *_a, **_k: (_ for _ in ()).throw(TimeoutError("read failed"))
    with pytest.raises(SheetV2Hold, match="sheet_read_failed"):
        sync_user_edits(db, tr, sid, exact_file_ids=["f6"])
    # Incomplete read response.
    tr.get_values = lambda *_a, **_k: {}
    with pytest.raises(SheetV2Hold, match="sheet_read_incomplete"):
        sync_user_edits(db, tr, sid, exact_file_ids=["f6"])
    tr.get_values = orig_get
    # Ambiguous duplicate exact ID.
    grid = tr.spreadsheets[sid]["tabs"][TAB_TRACKS]
    _ridx, row = _row(tr.spreadsheets[sid], "f6")
    grid.append(list(row))
    with pytest.raises(SheetV2Hold, match="duplicate_drive_id_in_sheet"):
        sync_user_edits(db, tr, sid, exact_file_ids=["f6"])


@pytest.mark.parametrize("failure_point", ["after_fourth_lock", "before_commit"])
def test_blank_lock_batch_injected_failure_rolls_back_everything(tmp_path, monkeypatch, failure_point):
    _target, cfg, db, tr, sid = _six_lock_fixture(tmp_path)
    snap = _scope_snapshot(db)
    updates_before = len(tr.value_updates)
    original = sheet_mod.set_manual_lock
    calls = {"count": 0}

    def failing_set_manual_lock(conn, file_id, field_name, value, **kwargs):
        calls["count"] += 1
        if failure_point == "after_fourth_lock" and calls["count"] == 5:
            raise RuntimeError("injected_after_four_locks")
        result = original(conn, file_id, field_name, value, **kwargs)
        if failure_point == "before_commit" and calls["count"] == 6:
            raise RuntimeError("injected_before_commit")
        return result

    monkeypatch.setattr(sheet_mod, "set_manual_lock", failing_set_manual_lock)
    with pytest.raises(RuntimeError, match="injected_"):
        sync_user_edits(db, tr, sid, exact_file_ids=["f2", "f6"])
    assert _scope_snapshot(db) == snap
    assert len(tr.value_updates) == updates_before
    with db.reader() as c:
        assert c.execute("SELECT COUNT(*) FROM manual_locks WHERE file_id IN ('f2','f6')").fetchone()[0] == 0


class _UncertainAckTransport(FakeSheetTransport):
    def __init__(self):
        super().__init__()
        self.uncertain_once = False
        self.remote_writes = 0

    def batch_update_values(self, spreadsheet_id, updates):
        self.remote_writes += 1
        result = super().batch_update_values(spreadsheet_id, updates)
        if self.uncertain_once:
            self.uncertain_once = False
            raise TimeoutError("remote acknowledgement lost after write")
        return result


def test_outbox_uncertain_ack_reconciles_by_readback_without_duplicate_write_or_journal(tmp_path):
    _legacy, target, cfg, db = _setup(tmp_path)
    tr = _UncertainAckTransport()
    sid = ensure_sheet_v2(db, cfg, tr, title=TITLE)["spreadsheet_id"]
    with db.writer() as c:
        c.execute("UPDATE files SET embedded_title=? WHERE file_id='f6'", ("Uncertain Ack Title",))
    enq = enqueue_projection_diff(db, tr, sid, exact_file_ids=["f6"])
    assert enq["enqueued"] >= 1
    remote_writes_before = tr.remote_writes
    tr.uncertain_once = True
    with db.reader() as c:
        journal_before = c.execute("SELECT COUNT(*) FROM sheet_edit_journal").fetchone()[0]
    fl = flush_outbox(db, tr, sid, exact_file_ids=["f6"], max_attempts=3)
    assert fl["applied"] == 1 and fl["failed"] == 1 and tr.remote_writes == remote_writes_before + 1
    _ridx, row = _row(tr.spreadsheets[sid], "f6")
    assert row[KEY_TO_COL["title"]] == "Uncertain Ack Title"
    with db.reader() as c:
        out = c.execute("SELECT status, attempts FROM sync_outbox WHERE file_id='f6' AND field_name='title'").fetchone()
        assert out["status"] == "applied" and out["attempts"] == 1
        assert c.execute("SELECT COUNT(*) FROM sync_outbox WHERE status IN ('pending','in_flight')").fetchone()[0] == 0
        applied = c.execute(
            "SELECT COUNT(*) FROM sheet_edit_journal WHERE row_file_id='f6' AND column_name='title' AND command_type='outbox_projection' AND result='applied'"
        ).fetchone()[0]
        assert applied == 1
        assert c.execute("SELECT COUNT(*) FROM sheet_edit_journal").fetchone()[0] == journal_before + 1
        assert c.execute("SELECT last_observed_value FROM sync_state WHERE spreadsheet_id=? AND tab_name=? AND file_id='f6' AND column_name='title'", (sid, TAB_TRACKS)).fetchone()[0] == "Uncertain Ack Title"
