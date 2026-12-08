"""v2.2.3 master bulk parent organisation: whole library, one approval, internal batches.

Pins requirement 3 and 11 of the release:

* a master plan evaluates the complete in-scope library and may list far more than 25 moves;
* approval is bound to the immutable master digest and the exact file IDs;
* execution runs automatically in internal batches of at most 25 with one operator approval;
* an interrupted run resumes at the first untouched file and never replays a mutation;
* a tampered/stale digest, duplicate execution and a concurrent run are refused;
* an unknown transport outcome is reconciled from read-back, never retried;
* a missing canonical destination folder is listed, created only on explicit folder approval,
  verified by read-back, and only then are the associated movements executed;
* every confirmed move can be rolled back from the journaled per-batch plans.

All Drive surfaces are local fakes; no Google client, network or live mutation is used.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from musicvault.core import master_parent
from musicvault.core.master_parent import (
    build_master_parent_plan,
    build_master_parent_rollback,
    execute_master_parent_plan,
    execute_master_parent_rollback,
    reconcile_master_parent_journal,
)
from musicvault.core.master_plan import (
    MASTER_PARENT_JOURNAL_KIND,
    load_journal,
    master_manifest_id,
)
from musicvault.core.parent_route_batch import (
    BATCH_HARD_CAP_ITEMS,
    ROUTE_SOURCE_TO_VAULT,
    ROUTE_VAULT_CORRECTION,
    compute_parent_batch_sha256,
)

from tests.test_v217_parent_route_batch import (
    HC,
    HS,
    HS_SUB,
    NESTED,
    FakeDrive,
    FakeSheet,
    _nodes,
    _setup,
    _snapshot,
)

SOURCE = "SOURCE"
VAULT = "VAULT"


def _many_files(count: int) -> dict:
    return {f"f{i:03d}": (f"Artist - Track {i:03d}.flac", [SOURCE]) for i in range(count)}


def _ids(count: int) -> list:
    return [f"f{i:03d}" for i in range(count)]


def _plan(config, db, drive, ids, **kwargs):
    return build_master_parent_plan(
        config, db, drive, manual_snapshot=_snapshot(config, db, ids), **kwargs
    )


def _execute(config, db, drive, plan, snapshot=None, **kwargs):
    return execute_master_parent_plan(
        config,
        db,
        drive,
        plan,
        plan["plan_sha256"],
        manual_snapshot=snapshot,
        **kwargs,
    )


class FolderDrive:
    """Fake Drive whose Vault can hide a folder until an approved creation makes it appear."""

    def __init__(self, inner: FakeDrive, hide=()):
        self.inner = inner
        self.hide = set(hide)
        self.created = {}
        self.create_calls = []
        self._next = 0

    def get_children_folders(self, root):
        out = {name: list(ids) for name, ids in self.inner.get_children_folders(root).items()}
        if str(root) == str(self.inner.vault):
            for name in self.hide:
                out.pop(name, None)
            for name, fid in self.created.items():
                out.setdefault(name, []).append(fid)
        return out

    def create_folder_once(self, parent_id, name, allow_live_writes=False):
        if not allow_live_writes:
            raise RuntimeError("live writes disabled")
        self.create_calls.append((str(parent_id), str(name)))
        self._next += 1
        fid = f"CREATED_FOLDER_{self._next}"
        self.created[str(name)] = fid
        self.inner.nodes[fid] = {
            "id": fid,
            "name": str(name),
            "parents": [str(parent_id)],
            "mimeType": "application/vnd.google-apps.folder",
            "trashed": False,
        }
        return fid

    def __getattr__(self, item):
        return getattr(self.inner, item)


# ---------------------------------------------------------------------------
# Whole-library master plan
# ---------------------------------------------------------------------------


def test_master_plan_lists_the_whole_library_not_a_25_file_slice(tmp_path):
    config, db, drive = _setup(tmp_path, _many_files(30))
    ids = _ids(30)
    plan = _plan(config, db, drive, ids, mode="all")

    assert plan["execution_mode"] == "master"
    assert plan["master_mode"] == "all"
    assert plan["counts"]["eligible"] == 30
    assert plan["counts"]["items"] == 30
    assert len(plan["items"]) == 30
    assert plan["counts"]["deferred"] == 0
    assert len({item["file_id"] for item in plan["items"]}) == 30
    # Every proposed destination is visible before approval.
    assert {item["destination_parent_id"] for item in plan["items"]} == {HS}
    assert all(item["destination_name"] == "Hardstyle" for item in plan["items"])
    assert plan["move_authorized"] is False and plan["executable"] is False
    assert plan["plan_sha256"] == compute_parent_batch_sha256(plan)
    assert drive.moves == []


def test_master_modes_pilot_custom_and_all(tmp_path):
    config, db, drive = _setup(tmp_path, _many_files(12))
    ids = _ids(12)
    pilot = _plan(config, db, drive, ids, mode="pilot")
    custom = _plan(config, db, drive, ids, mode="custom", limit=7)
    everything = _plan(config, db, drive, ids, mode="all")

    assert len(pilot["items"]) == 10
    assert pilot["counts"]["deferred"] == 2
    assert pilot["deferred"][0]["reason"] == "batch_cap_reached"
    assert len(custom["items"]) == 7
    assert custom["max_items"] == 7
    assert len(everything["items"]) == 12
    with pytest.raises(ValueError):
        _plan(config, db, drive, ids, mode="custom")


def test_master_plan_covers_source_and_existing_vault_corrections(tmp_path):
    config, db, drive = _setup(
        tmp_path,
        {
            "src1": ("A - From Source.flac", [SOURCE]),
            "vault1": ("B - Wrong Vault Folder.flac", [HC]),
            "nested1": ("C - Nested Source.flac", [NESTED]),
        },
        evidence={"src1": "Hardstyle", "vault1": "Hardstyle", "nested1": "Hardcore"},
    )
    ids = ["src1", "vault1", "nested1"]
    plan = _plan(config, db, drive, ids, mode="all")

    kinds = {item["file_id"]: item["route_kind"] for item in plan["items"]}
    assert kinds == {
        "src1": ROUTE_SOURCE_TO_VAULT,
        "vault1": ROUTE_VAULT_CORRECTION,
        "nested1": ROUTE_SOURCE_TO_VAULT,
    }
    assert plan["counts"]["source_to_vault"] == 2
    assert plan["counts"]["vault_correction"] == 1
    destinations = {item["file_id"]: item["destination_parent_id"] for item in plan["items"]}
    assert destinations == {"src1": HS, "vault1": HS, "nested1": HC}


# ---------------------------------------------------------------------------
# One approval, automatic internal batches
# ---------------------------------------------------------------------------


def test_one_approval_executes_more_than_25_moves_in_internal_batches(tmp_path):
    config, db, drive = _setup(tmp_path, _many_files(30))
    ids = _ids(30)
    snapshot = _snapshot(config, db, ids)
    plan = build_master_parent_plan(
        config, db, drive, manual_snapshot=snapshot, mode="all"
    )
    journal_path = tmp_path / "master_parent.json"

    result = _execute(
        config, db, drive, plan, snapshot=snapshot, journal_path=journal_path
    )

    assert result["status"] == "applied"
    assert result["counts"]["moved"] == 30
    assert result["counts"]["pending"] == 0
    assert result["batches"] == 2  # 25 + 5, both under the internal safety cap
    assert len(drive.moves) == 30
    assert all(move[1] == HS for move in drive.moves)
    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    assert journal["kind"] == MASTER_PARENT_JOURNAL_KIND
    assert journal["plan_sha256"] == plan["plan_sha256"]
    assert [batch["counts"]["moved"] for batch in journal["batches"]] == [25, 5]
    assert all(len(batch["file_ids"]) <= BATCH_HARD_CAP_ITEMS for batch in journal["batches"])
    assert journal["progress"]["completed"] == 30
    assert journal["progress"]["activity"] == "finished"
    # Membership was committed locally only after verified read-back.
    assert all(db.get_track(fid).parent_id == HS for fid in ids)


def test_tampered_plan_and_missing_digest_are_refused_before_any_move(tmp_path):
    config, db, drive = _setup(tmp_path, _many_files(3))
    ids = _ids(3)
    plan = _plan(config, db, drive, ids, mode="all")

    tampered = json.loads(json.dumps(plan))
    tampered["items"][0]["destination_parent_id"] = HC
    with pytest.raises(RuntimeError, match="confirm-sha256"):
        execute_master_parent_plan(
            config, db, drive, tampered, plan["plan_sha256"], manual_snapshot=_snapshot(config, db, ids)
        )
    with pytest.raises(RuntimeError, match="confirm-sha256"):
        execute_master_parent_plan(
            config, db, drive, plan, "0" * 64, manual_snapshot=_snapshot(config, db, ids)
        )
    assert drive.moves == []


def test_a_partial_per_id_approval_cannot_silently_narrow_or_widen_the_plan(tmp_path):
    config, db, drive = _setup(tmp_path, _many_files(3))
    ids = _ids(3)
    snapshot = _snapshot(config, db, ids)
    plan = build_master_parent_plan(config, db, drive, manual_snapshot=snapshot, mode="all")

    with pytest.raises(RuntimeError, match="approvals"):
        execute_master_parent_plan(
            config,
            db,
            drive,
            plan,
            plan["plan_sha256"],
            approve_file_ids=ids[:2],
            manual_snapshot=snapshot,
        )
    with pytest.raises(RuntimeError, match="approvals"):
        execute_master_parent_plan(
            config,
            db,
            drive,
            plan,
            plan["plan_sha256"],
            approve_file_ids=ids + ["unknown"],
            manual_snapshot=snapshot,
        )
    assert drive.moves == []


def test_duplicate_execution_of_the_same_approved_digest_is_refused(tmp_path):
    config, db, drive = _setup(tmp_path, _many_files(3))
    ids = _ids(3)
    snapshot = _snapshot(config, db, ids)
    plan = build_master_parent_plan(config, db, drive, manual_snapshot=snapshot, mode="all")

    _execute(config, db, drive, plan, snapshot=snapshot)
    moves_after_first = len(drive.moves)
    assert moves_after_first == 3

    with pytest.raises(RuntimeError, match="duplicate"):
        _execute(config, db, drive, plan, snapshot=snapshot)
    assert len(drive.moves) == moves_after_first


def test_a_concurrent_run_is_refused_by_the_shared_database_lock(tmp_path):
    from musicvault.db_lock import database_lock

    config, db, drive = _setup(tmp_path, _many_files(2))
    ids = _ids(2)
    snapshot = _snapshot(config, db, ids)
    plan = build_master_parent_plan(config, db, drive, manual_snapshot=snapshot, mode="all")

    with database_lock(Path(config.db_path)):
        with pytest.raises(RuntimeError, match="database lock"):
            _execute(config, db, drive, plan, snapshot=snapshot)
    assert drive.moves == []


def test_interrupted_execution_resumes_without_replaying_work(tmp_path, monkeypatch):
    config, db, drive = _setup(tmp_path, _many_files(30))
    ids = _ids(30)
    snapshot = _snapshot(config, db, ids)
    plan = build_master_parent_plan(config, db, drive, manual_snapshot=snapshot, mode="all")
    real = master_parent.execute_parent_route_batch_plan
    calls = {"n": 0}

    def interrupted(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise KeyboardInterrupt("operator pressed Ctrl+C between batches")
        return real(*args, **kwargs)

    monkeypatch.setattr(master_parent, "execute_parent_route_batch_plan", interrupted)
    with pytest.raises(KeyboardInterrupt):
        _execute(config, db, drive, plan, snapshot=snapshot, journal_path=tmp_path / "j.json")

    assert len(drive.moves) == 25
    journal = load_journal(db, master_manifest_id(MASTER_PARENT_JOURNAL_KIND, plan["plan_sha256"]))
    assert journal["status"] == "in_progress"
    assert sum(1 for rec in journal["items"].values() if rec["state"] == "moved") == 25

    monkeypatch.setattr(master_parent, "execute_parent_route_batch_plan", real)
    resumed = _execute(config, db, drive, plan, snapshot=snapshot)

    assert resumed["status"] == "resumed"
    assert resumed["counts"]["moved"] == 30
    assert len(drive.moves) == 30
    moved_ids = [move[0] for move in drive.moves]
    assert len(moved_ids) == len(set(moved_ids)), "no file may be moved twice"


def test_an_unknown_transport_outcome_is_reconciled_never_retried(tmp_path):
    config, db, drive = _setup(tmp_path, _many_files(3))
    ids = _ids(3)
    snapshot = _snapshot(config, db, ids)
    plan = build_master_parent_plan(config, db, drive, manual_snapshot=snapshot, mode="all")

    uncertain = ids[1]
    original_move = drive.move_file

    def move_then_lose_response(fid, new_parent_id, old_parent_id, allow_live_writes=False):
        response = original_move(
            fid, new_parent_id, old_parent_id, allow_live_writes=allow_live_writes
        )
        if str(fid) == uncertain:
            drive.fail_inspect.add(str(fid))
            raise TimeoutError("server applied the move but the response was lost")
        return response

    drive.move_file = move_then_lose_response
    result = _execute(config, db, drive, plan, snapshot=snapshot)

    assert result["counts"]["moved"] == 2
    assert result["counts"]["unknown"] == 1
    assert uncertain in result["needs_reconcile"]
    moves_after_first = len(drive.moves)

    again = _execute(config, db, drive, plan, snapshot=snapshot)
    assert again["manifest_id"] == result["manifest_id"]
    assert len(drive.moves) == moves_after_first, "an unknown outcome must never be retried"

    # Reconciliation reads the live parent and never mutates; with the read-back restored it
    # reports the move that actually happened.
    drive.fail_inspect.clear()
    reconcilied = reconcile_master_parent_journal(
        config, db, drive, result["manifest_id"], journal_path=tmp_path / "reconcile.json"
    )
    states = {entry["file_id"]: entry["state"] for entry in reconcilied["resolved"]}
    assert states[uncertain] == "moved"
    assert len(drive.moves) == moves_after_first


# ---------------------------------------------------------------------------
# Missing destination folders (requirement 11)
# ---------------------------------------------------------------------------


def test_missing_destination_is_listed_but_never_created_during_preview(tmp_path):
    config, db, drive = _setup(
        tmp_path, {"f1": ("Artist - Track.flac", [SOURCE])}, evidence={"f1": "Techno"}
    )
    folder_drive = FolderDrive(drive, hide=["Techno"])
    ids = ["f1"]
    plan = build_master_parent_plan(
        config, db, folder_drive, manual_snapshot=_snapshot(config, db, ids), mode="all"
    )

    from musicvault.core.vault_folders import folder_key as canonical_folder_key

    techno_key = canonical_folder_key(config.vault_folder_id, "Techno")
    assert plan["items"] == []
    assert plan["counts"]["folder_proposals"] == 1
    proposal = plan["folder_proposals"][0]
    assert proposal["file_id"] == "f1"
    assert proposal["folder_key"] == techno_key
    assert proposal["parent_folder_key"] == "Techno"
    assert proposal["reason"] == "destination_folder_missing_requires_approved_creation"
    assert plan["proposed_folders"] == [
        {
            "folder_key": techno_key,
            "parent_folder_key": "Techno",
            "path": "Techno",
            "file_ids": ["f1"],
            "parents": ["Techno"],
            "action": "create_then_move",
        }
    ]
    assert folder_drive.create_calls == []

    # Without explicit folder approval nothing is created and nothing moves.
    result = _execute(config, db, folder_drive, plan, snapshot=_snapshot(config, db, ids))
    assert result["folder_creation"]["status"] == "awaiting_explicit_approval"
    assert folder_drive.create_calls == []
    assert drive.moves == []


def test_approved_missing_folder_is_created_verified_then_the_file_moves(tmp_path):
    def hook(config):
        config.set("DRY_RUN", "false")
        config.set("VAULT_FOLDER_APPLY_ENABLED", "true")

    config, db, drive = _setup(
        tmp_path,
        {"f1": ("Artist - Track.flac", [SOURCE])},
        evidence={"f1": "Techno"},
        config_hook=hook,
    )
    folder_drive = FolderDrive(drive, hide=["Techno"])
    ids = ["f1"]
    snapshot = _snapshot(config, db, ids)
    plan = build_master_parent_plan(config, db, folder_drive, manual_snapshot=snapshot, mode="all")

    from musicvault.core.vault_folders import folder_key as canonical_folder_key

    result = _execute(
        config,
        db,
        folder_drive,
        plan,
        snapshot=snapshot,
        approve_folder_keys=[canonical_folder_key(config.vault_folder_id, "Techno")],
        journal_path=tmp_path / "master_folder.json",
    )

    assert folder_drive.create_calls == [(config.vault_folder_id, "Techno")]
    assert result["folder_creation"]["status"] == "created"
    assert result["folder_creation"]["followup_matched"] == 1
    assert result["counts"]["moved"] == 1
    assert drive.moves == [("f1", "CREATED_FOLDER_1", config.source_folder_id)]
    assert db.get_track("f1").parent_id == "CREATED_FOLDER_1"
    journal = load_journal(db, result["manifest_id"])
    assert journal["folder_creation"]["status"] == "created"
    assert journal["folder_followup"]["matched"] == 1


# ---------------------------------------------------------------------------
# Rollback
# ---------------------------------------------------------------------------


def test_master_rollback_restores_every_journaled_batch(tmp_path):
    config, db, drive = _setup(
        tmp_path,
        {
            **{f"s{i}": (f"S - {i}.flac", [SOURCE]) for i in range(28)},
            "v1": ("V - correction.flac", [HC]),
        },
        evidence={**{f"s{i}": "Hardstyle" for i in range(28)}, "v1": "Hardstyle"},
    )
    ids = sorted({f"s{i}" for i in range(28)} | {"v1"})
    snapshot = _snapshot(config, db, ids)
    plan = build_master_parent_plan(config, db, drive, manual_snapshot=snapshot, mode="all")
    execution = _execute(config, db, drive, plan, snapshot=snapshot)
    assert execution["counts"]["moved"] == 29
    assert len(plan["items"]) == 29

    rollback = build_master_parent_rollback(db, execution["manifest_id"])
    assert rollback["mode"] == "drive_master_parent_rollback"
    assert len(rollback["items"]) == 29
    assert {item["restore_kind"] for item in rollback["items"]} == {"source_parent", "vault_parent"}

    result = execute_master_parent_rollback(
        config,
        db,
        drive,
        rollback,
        rollback["plan_sha256"],
        journal_path=tmp_path / "rollback.json",
    )
    assert result["restored"] == 29
    for i in range(28):
        assert db.get_track(f"s{i}").is_live_source is True
    # The internal Vault correction goes back to its original Vault folder, not the Source root.
    assert db.get_track("v1").parent_id == HC
    assert db.get_track("v1").is_live_source is False
    assert HS in {node for _fid, node, _orig in drive.moves}
    assert HC in {node for _fid, node, _orig in drive.moves}


def test_master_rollback_digest_tamper_is_refused(tmp_path):
    config, db, drive = _setup(tmp_path, _many_files(2))
    ids = _ids(2)
    snapshot = _snapshot(config, db, ids)
    plan = build_master_parent_plan(config, db, drive, manual_snapshot=snapshot, mode="all")
    execution = _execute(config, db, drive, plan, snapshot=snapshot)
    rollback = build_master_parent_rollback(db, execution["manifest_id"])
    rollback["items"][0]["original_parent_id"] = "ATTACKER"
    with pytest.raises(RuntimeError, match="confirm-sha256"):
        execute_master_parent_rollback(config, db, drive, rollback, rollback["plan_sha256"])


# ---------------------------------------------------------------------------
# Field-level eligibility through the master plan (requirement 5 wiring)
# ---------------------------------------------------------------------------


def test_parent_route_does_not_require_unrelated_optional_metadata(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", [SOURCE])})
    with db._get_connection() as conn:
        conn.execute(
            "UPDATE tracks SET research_status='partial', research_incomplete=1, "
            "research_attempts=1, provider_calls_json='{}' WHERE file_id='f1'"
        )
    ids = ["f1"]
    snapshot = _snapshot(config, db, ids)

    legacy = _plan(config, db, drive, ids, mode="all", field_level=False)
    field_level = _plan(config, db, drive, ids, mode="all", field_level=True)

    assert legacy["items"] == []
    assert legacy["counts"]["holds_by_reason"].get("research_not_terminal") == 1
    assert [item["file_id"] for item in field_level["items"]] == ["f1"]
    assert field_level["field_level_eligibility"] is True
    assert field_level["items"][0]["decision_digest"] != legacy["plan_sha256"]
