"""v2.2.2 full-library parent routing and batch advancement.

The v2.1.7 planner built its scope candidate pool from the first 400 alphabetical IDs. That made
every eligible file after that boundary permanently unreachable even though the execution cap was
only 10/25. These tests pin the corrected contract:

* the pool is the complete in-scope source+Vault membership (900 + 1,395 = 2,295 production shape);
* only the execution batch is bounded, and a later plan advances past a successful batch;
* a correct destination (including a nested descendant) is a no-op, never a re-move;
* routing items expose ``parent``/``accepted_parent`` aliases so the same JSON is consumable by the
  folder planner, whose contract does not spell the field ``parent_genre``.

All Drive and Sheet interactions are local fakes; no network or live mutation is involved.
"""
from musicvault.config import Config
from musicvault.core.parent_route_batch import (
    BATCH_HARD_CAP_ITEMS,
    ROUTE_SOURCE_TO_VAULT,
    _scope_candidate_ids,
    build_parent_route_batch_plan,
    execute_parent_route_batch_plan,
)
from musicvault.db import Database

from tests.test_v217_parent_route_batch import (
    HC,
    HS,
    FakeDrive,
    _nodes,
    _setup,
    _snapshot,
    _sonovault,
)


def _synthetic_snapshot(ids):
    """Minimal already-checked Sheet snapshot for the 2,295-row membership test.

    The exact Sheet semantics are covered by test_v216/v217; this test is about pool completeness,
    so the snapshot only has to carry a successful manual status for every exact ID.
    """
    return {
        "mode": "sheet+locks",
        "sheet_checked": True,
        "digest": "full-library-fixture",
        "files": {
            str(fid): {"file_id": str(fid), "status": "ok", "snapshot": str(fid)}
            for fid in ids
        },
    }


def _seed_membership_library(tmp_path):
    """Create 900 source + 1,395 Vault tracks and the matching fake Drive nodes.

    Only the alphabetically last track carries usable classification evidence. Reaching it proves
    the planner evaluated the whole membership rather than a 400-ID prefix.
    """
    config = Config(tmp_path)
    db = Database(config.db_path)
    # 899 ordinary source files plus the target make the production 900-source total.
    source_ids = [f"src{i:04d}" for i in range(899)]
    vault_ids = [f"vlt{i:04d}" for i in range(1395)]
    target = "zz_target"
    all_ids = source_ids + vault_ids + [target]

    specs = {
        config.source_folder_id: ("Source", [], "folder"),
        config.vault_folder_id: ("Vault", [], "folder"),
        HS: ("Hardstyle", [config.vault_folder_id], "folder"),
        HC: ("Hardcore", [config.vault_folder_id], "folder"),
    }
    for i, fid in enumerate(source_ids):
        specs[fid] = (f"A{i:04d}.flac", [config.source_folder_id], "audio")
    for i, fid in enumerate(vault_ids):
        specs[fid] = (f"B{i:04d}.flac", [config.vault_folder_id], "audio")
    specs[target] = ("ZZZZ Target.flac", [config.source_folder_id], "audio")
    drive = FakeDrive(config, _nodes(specs))

    with db._get_connection() as conn:
        for fid in all_ids:
            name = specs[fid][0]
            parent = specs[fid][1][0]
            conn.execute(
                "INSERT INTO tracks (file_id, name, parent_id, artist, title, duration, version, "
                "research_status, research_version, research_attempts, hydration_status, "
                "is_live_source, quarantined) "
                "VALUES (?, ?, ?, 'Artist', ?, 180.0, 'v1', 'success', 'v1', 1, 'success', ?, 0)",
                (fid, name, parent, f"Title {fid}", 0),
            )
        for fid in source_ids + [target]:
            conn.execute(
                "INSERT INTO root_membership (role, root_id, file_id, parent_id, path_json, scan_id) "
                "VALUES ('source', ?, ?, ?, '[]', 1)",
                (config.source_folder_id, fid, config.source_folder_id),
            )
        for fid in vault_ids:
            conn.execute(
                "INSERT INTO root_membership (role, root_id, file_id, parent_id, path_json, scan_id) "
                "VALUES ('destination', ?, ?, ?, '[]', 1)",
                (config.vault_folder_id, fid, HC),
            )
    db.save_candidates(target, [_sonovault("Hardstyle")], content_version="v1")
    return config, db, drive, all_ids, target


def test_candidate_pool_is_the_complete_900_plus_1395_membership(tmp_path):
    config, db, drive, all_ids, target = _seed_membership_library(tmp_path)

    pool = _scope_candidate_ids(db, "all")
    assert len(pool) == 2295
    assert set(pool) == set(all_ids)
    assert len(_scope_candidate_ids(db, "source")) == 900
    assert len(_scope_candidate_ids(db, "vault")) == 1395

    plan = build_parent_route_batch_plan(
        config,
        db,
        drive,
        scope="all",
        max_items=10,
        manual_snapshot=_synthetic_snapshot(all_ids),
    )
    assert plan["counts"]["candidates"] == 2295
    assert plan["counts"]["candidate_pool_total"] == 2295
    assert plan["counts"]["candidate_pool_truncated"] is False
    assert plan["counts"]["evaluated"] == 2295
    assert plan["candidate_pool_policy"] == "all_in_scope_membership"
    # The only eligible file sorts last: without a complete pool it is unreachable.
    assert [item["file_id"] for item in plan["items"]] == [target]
    assert plan["items"][0]["route_kind"] == ROUTE_SOURCE_TO_VAULT
    assert plan["items"][0]["destination_parent_id"] == HS


def test_an_eligible_track_after_the_old_400_id_boundary_is_found(tmp_path):
    files = {f"f{n:03d}": (f"A - B{n:03d}.flac", ["SOURCE"]) for n in range(405)}
    files["zz"] = ("ZZZ - Last.flac", ["SOURCE"])
    evidence = {fid: "" for fid in files}
    evidence["zz"] = "Hardstyle"
    config, db, drive = _setup(tmp_path, files, evidence=evidence)

    plan = build_parent_route_batch_plan(
        config,
        db,
        drive,
        scope="source",
        max_items=5,
        manual_snapshot=_snapshot(config, db, sorted(files)),
    )
    assert plan["counts"]["candidates"] == 406
    assert [item["file_id"] for item in plan["items"]] == ["zz"]


def test_execution_batch_stays_bounded_while_the_pool_is_complete(tmp_path):
    files = {f"f{n:02d}": (f"A - B{n:02d}.flac", ["SOURCE"]) for n in range(30)}
    config, db, drive = _setup(tmp_path, files)
    snapshot = _snapshot(config, db, sorted(files))
    plan = build_parent_route_batch_plan(
        config, db, drive, scope="source", max_items=BATCH_HARD_CAP_ITEMS,
        manual_snapshot=snapshot,
    )
    assert plan["counts"]["candidates"] == 30
    assert plan["counts"]["items"] == BATCH_HARD_CAP_ITEMS
    assert plan["counts"]["deferred"] == 5
    assert plan["max_items"] == BATCH_HARD_CAP_ITEMS


def test_consecutive_plans_advance_past_a_successful_batch(tmp_path):
    files = {f"f{n:02d}": (f"A - B{n:02d}.flac", ["SOURCE"]) for n in range(30)}
    config, db, drive = _setup(tmp_path, files)
    snapshot = _snapshot(config, db, sorted(files))

    batches = []
    for _ in range(3):
        plan = build_parent_route_batch_plan(
            config, db, drive, scope="all", max_items=10, manual_snapshot=snapshot
        )
        ids = [item["file_id"] for item in plan["items"]]
        assert len(ids) == 10
        batches.append(ids)
        result = execute_parent_route_batch_plan(
            config,
            db,
            drive,
            plan,
            plan["plan_sha256"],
            approve_file_ids=ids,
            manual_snapshot=snapshot,
        )
        assert result["counts"]["moved"] == 10

    assert len(set().union(*map(set, batches))) == 30
    assert batches[0] != batches[1] != batches[2]

    # After all 30 are correctly placed, the same planner is a no-op, not a re-move.
    final = build_parent_route_batch_plan(
        config, db, drive, scope="all", max_items=10, manual_snapshot=snapshot
    )
    assert final["counts"]["items"] == 0
    assert final["counts"]["already_correct"] == 30
    assert len(drive.moves) == 30


def test_route_items_expose_folder_planner_parent_aliases(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["SOURCE"])})
    plan = build_parent_route_batch_plan(
        config,
        db,
        drive,
        file_ids=["f1"],
        manual_snapshot=_snapshot(config, db, ["f1"]),
    )
    item = plan["items"][0]
    assert item["parent_genre"] == "Hardstyle"
    assert item["parent"] == item["parent_genre"]
    assert item["accepted_parent"] == item["parent_genre"]


def test_scope_filters_use_the_shared_role_contract(tmp_path):
    config, db, drive = _setup(
        tmp_path,
        {
            "src": ("S - T.flac", ["SOURCE"]),
            "vlt": ("V - W.flac", [HC]),
        },
        evidence={"src": "Hardstyle", "vlt": "Hardstyle"},
    )
    snapshot = _snapshot(config, db, ["src", "vlt"])

    source_plan = build_parent_route_batch_plan(
        config, db, drive, scope="source", manual_snapshot=snapshot
    )
    vault_plan = build_parent_route_batch_plan(
        config, db, drive, scope="vault", manual_snapshot=snapshot
    )
    all_plan = build_parent_route_batch_plan(
        config, db, drive, scope="all", manual_snapshot=snapshot
    )
    assert [i["file_id"] for i in source_plan["items"]] == ["src"]
    assert [i["file_id"] for i in vault_plan["items"]] == ["vlt"]
    assert {i["file_id"] for i in all_plan["items"]} == {"src", "vlt"}


def test_nested_source_and_wrong_vault_parent_are_both_in_the_full_pool(tmp_path):
    config, db, drive = _setup(
        tmp_path,
        {
            "nested": ("N - S.flac", ["SRC_NESTED"]),
            "wrong": ("V - W.flac", [HC]),
        },
        evidence={"nested": "Hardstyle", "wrong": "Hardstyle"},
    )
    plan = build_parent_route_batch_plan(
        config,
        db,
        drive,
        scope="all",
        max_items=10,
        manual_snapshot=_snapshot(config, db, ["nested", "wrong"]),
    )
    assert {i["file_id"]: i["route_kind"] for i in plan["items"]} == {
        "nested": ROUTE_SOURCE_TO_VAULT,
        "wrong": "vault_correction",
    }
    assert all(i["destination_parent_id"] == HS for i in plan["items"])
