"""v2.2.6 execution regressions: verified folder states and bounded Sheet batches.

These tests pin the three v2.2.5 production defects that blocked the release:

* an absent destination folder ID was reported as a missing folder, so the planner suggested folder
  creation from no evidence;
* a missing verifier was treated as a verified placement, so a track could be "ready to move"
  without a live check;
* a whole-library Sheet plan over the 25-row limit returned an empty payload with no path to
  execution, and the benchmark labelled a modelled figure and a synthetic verifier as measured.

Everything is local: no Google client, no network, no production write.
"""
from __future__ import annotations

import pytest

from musicvault.core import parent_planner
from musicvault.core.folder_inventory import (
    ACTION_BLOCKED,
    ACTION_CREATE,
    ACTION_NONE,
    FolderInventory,
    STATE_AMBIGUOUS,
    STATE_ERROR,
    STATE_EXISTS,
    STATE_MISSING,
    STATE_UNKNOWN,
    plan_folder_creation,
)
from musicvault.core.sheet_batch_queue import (
    approve_queue,
    batch_payload,
    build_batch_queue,
    classify_batches,
    compute_batch_digest,
    next_runnable_batch,
    plan_resume,
    reconcile_queue,
)
from musicvault.core.sheet_live import CellFact, SheetSnapshot, build_live_field_plan

VAULT = "V"


# ------------------------------------------------------------------------------------------------
# Folder inventory states
# ------------------------------------------------------------------------------------------------

def test_inventory_separates_exists_missing_ambiguous_and_unknown():
    inventory = FolderInventory()
    inventory.seed(VAULT, {"Hardstyle": ["HS"], "House": ["H1", "H2"], "Techno": ["T"]})
    inventory.seed("HS", {"Rawstyle": ["HS-R"]})

    exists = inventory.resolve(VAULT, "Hardstyle/Rawstyle")
    assert exists["state"] == STATE_EXISTS
    assert exists["folder_id"] == "HS-R"

    missing = inventory.resolve(VAULT, "Trance")
    assert missing["state"] == STATE_MISSING
    assert missing["requires_creation"] is True

    ambiguous = inventory.resolve(VAULT, "House")
    assert ambiguous["state"] == STATE_AMBIGUOUS
    assert ambiguous["requires_creation"] is False
    assert ambiguous["ambiguous_ids"] == ["H1", "H2"]

    unread = FolderInventory().resolve(VAULT, "Hardstyle")
    assert unread["state"] in (STATE_UNKNOWN, STATE_ERROR)
    assert unread["requires_creation"] is False


def test_incomplete_read_is_error_and_never_authorises_creation():
    inventory = FolderInventory()
    inventory.seed(VAULT, {"Hardstyle": ["HS"]}, complete=False)
    resolved = inventory.resolve(VAULT, "Trance")
    assert resolved["state"] in (STATE_UNKNOWN, STATE_ERROR)
    assert resolved["requires_creation"] is False


def test_lister_failure_is_reported_not_read_as_empty():
    calls = []

    def lister(parent_id):
        calls.append(parent_id)
        raise RuntimeError("quota exceeded")

    inventory = FolderInventory(lister)
    resolved = inventory.resolve(VAULT, "Hardstyle")
    assert resolved["state"] == STATE_ERROR
    assert "quota exceeded" in resolved["detail"]
    assert calls == [VAULT]
    assert inventory.errors


def test_folder_listing_is_cached_once_per_parent():
    reads = []

    def lister(parent_id):
        reads.append(parent_id)
        return {"Hardstyle": ["HS"]}

    inventory = FolderInventory(lister)
    inventory.resolve(VAULT, "Hardstyle")
    inventory.resolve(VAULT, "Hardstyle")
    assert reads == [VAULT]
    assert inventory.cache_hits >= 1


def test_folder_creation_plan_has_one_action_per_path_and_never_creates_ambiguity():
    inventory = FolderInventory()
    inventory.seed(VAULT, {"House": ["H1", "H2"]})
    plan = plan_folder_creation(
        inventory,
        [
            {"root_id": VAULT, "path": "Hardstyle"},
            {"root_id": VAULT, "path": "Hardstyle"},
            {"root_id": VAULT, "path": "House"},
            {"root_id": VAULT, "path": "Techno"},
        ],
    )
    actions = {item["path"]: item for item in plan["actions"]}
    assert actions["Hardstyle"]["action"] == ACTION_CREATE
    assert actions["House"]["action"] == ACTION_BLOCKED
    assert plan["counts"]["duplicate_suppressed"] == 1
    assert plan["counts"][ACTION_CREATE] == 2  # Hardstyle and Techno (verified missing)
    assert plan["safety"]["no_create_on_duplicate_name"] is True


# ------------------------------------------------------------------------------------------------
# Parent planner
# ------------------------------------------------------------------------------------------------

def _track(fid, *, genre="Hardstyle", sheet_genre="", current="OTHER", source="vault"):
    return {
        "file_id": fid,
        "name": fid,
        "parent_genre": genre,
        "parent_confidence": "HIGH",
        "parent_provenance": ["musicbrainz"],
        "identity_verified": True,
        "quarantined": False,
        "authority_read_ok": True,
        "current_folder_id": current,
        "current_folder_path": "",
        "sheet_genre": sheet_genre,
        "source_root": source,
    }


def _vault_inventory():
    inventory = FolderInventory()
    inventory.seed(VAULT, {"Hardstyle": ["HS"], "Hardcore": ["HC"], "House": ["H1", "H2"]})
    return inventory


def test_no_verifier_can_never_yield_ready_to_move():
    plan = parent_planner.plan_parent_movements(
        [_track("f1")], inventory=_vault_inventory(), roots={"vault": VAULT}
    )
    assert plan["counts"]["ready_to_move"] == 0
    assert plan["counts"]["requires_live_verification"] == 1
    assert plan["proposals"][0]["outcome"] == parent_planner.OUTCOME_NEEDS_VERIFICATION
    assert plan["safety"]["no_ready_move_without_verification"] is True


def test_verified_different_parent_is_ready_and_same_parent_is_already_placed():
    def verify(fid):
        return {
            "verified": True,
            "current_folder_id": "OTHER" if fid == "move" else "HS",
            "current_folder_path": "",
        }

    plan = parent_planner.plan_parent_movements(
        [_track("move"), _track("placed", current="HS")],
        inventory=_vault_inventory(),
        roots={"vault": VAULT},
        verify=verify,
    )
    outcomes = {item["file_id"]: item["outcome"] for item in plan["proposals"]}
    assert outcomes["move"] == parent_planner.OUTCOME_READY
    assert outcomes["placed"] == parent_planner.OUTCOME_ALREADY_PLACED
    assert plan["counts"]["ready_to_move"] == 1
    assert plan["counts"]["already_correctly_placed"] == 1


def test_unverified_or_trashed_file_is_rejected_not_moved():
    def verify(fid):
        return {"verified": False, "trashed": True, "current_folder_id": "OTHER"}

    plan = parent_planner.plan_parent_movements(
        [_track("f1")], inventory=_vault_inventory(), roots={"vault": VAULT}, verify=verify
    )
    assert plan["counts"]["rejected"] == 1
    assert plan["counts"]["ready_to_move"] == 0


def test_absent_folder_id_is_unknown_not_missing():
    plan = parent_planner.plan_parent_movements([_track("f1")])
    assert plan["counts"]["missing_destination_folder"] == 0
    assert plan["counts"]["destination_folder_unknown"] == 1
    assert plan["proposals"][0]["create_folder"] is False


def test_verified_missing_folder_is_planned_and_ambiguous_folder_is_not_created():
    plan = parent_planner.plan_parent_movements(
        [_track("missing", genre="Trance"), _track("ambiguous", genre="House")],
        inventory=_vault_inventory(),
        roots={"vault": VAULT},
    )
    by_id = {item["file_id"]: item for item in plan["proposals"]}
    assert by_id["missing"]["outcome"] == parent_planner.OUTCOME_MISSING_FOLDER
    assert by_id["missing"]["create_folder"] is True
    assert by_id["ambiguous"]["outcome"] == parent_planner.OUTCOME_AMBIGUOUS_FOLDER
    assert by_id["ambiguous"]["create_folder"] is False
    assert plan["counts"]["missing_destination_folder"] == 1
    assert plan["counts"]["destination_folder_ambiguous"] == 1


def test_sheet_genre_conflict_holds_the_move():
    plan = parent_planner.plan_parent_movements(
        [_track("f1", genre="Hardstyle", sheet_genre="Techno")],
        inventory=_vault_inventory(),
        roots={"vault": VAULT},
    )
    assert plan["counts"]["held_for_authority_conflict"] == 1
    assert plan["counts"]["metadata_eligible"] == 0


def test_every_candidate_has_exactly_one_outcome():
    tracks = [
        _track("ready"),
        _track("placed", current="HS"),
        _track("missing", genre="Trance"),
        _track("ambiguous", genre="House"),
        _track("conflict", sheet_genre="Techno"),
        _track("manual", genre=""),
    ]
    plan = parent_planner.plan_parent_movements(
        tracks, inventory=_vault_inventory(), roots={"vault": VAULT}
    )
    recon = plan["reconciliation"]
    assert recon["balanced"] is True
    assert recon["accounted"] == len(plan["proposals"])
    assert sum(plan["outcome_counts"].values()) == recon["candidates"]


def test_benchmark_labels_modelled_before_and_observed_after():
    tracks = [_track(f"f{index}") for index in range(10)]
    fixture = parent_planner.benchmark_planner(tracks, inventory=_vault_inventory(), roots={"vault": VAULT})
    assert fixture["modelled_before_calls"] == 10
    assert fixture["observed_after_calls"] == 0
    assert fixture["measured"] is False
    assert fixture["evidence"] == "fixture_planner_calls_only"

    def verify(fid):
        return {"verified": True, "current_folder_id": "OTHER", "current_folder_path": ""}

    observed = parent_planner.benchmark_planner(
        tracks, inventory=_vault_inventory(), roots={"vault": VAULT}, verify=verify
    )
    assert observed["observed_verification_calls"] == 10
    assert observed["measured"] is True
    assert observed["before_is_modelled"] is True


# ------------------------------------------------------------------------------------------------
# Live Sheet plan and batch queue
# ------------------------------------------------------------------------------------------------

def _cell(value="", state="confirmed_empty", row=2, col=4):
    return CellFact(value=value, state=state, row_num=row, col_index_0=col, range=f"Tracks!E{row}")


def _record(fid, **kwargs):
    resolved = {
        "bpm": kwargs.pop("bpm", "150"),
        "key": kwargs.pop("key", ""),
        "genre": kwargs.pop("genre", ""),
        "subgenre": kwargs.pop("subgenre", ""),
    }
    confidence = kwargs.pop("confidence", "HIGH")
    fields = {}
    for name, value in resolved.items():
        fields[name] = {
            "candidate_value": value,
            "confidence": confidence if value else "",
            "provenance": ["musicbrainz"] if value else [],
            "resolved_value": value,
            "durable": kwargs.get(f"durable_{name}"),
            "manual_lock": kwargs.get(f"lock_{name}"),
            "sheet_value": "",
            "conflicts": kwargs.get(f"conflicts_{name}") or [],
        }
    return {"file_id": fid, "name": fid, "fields": fields}


def _snapshot(rows):
    snapshot = SheetSnapshot(spreadsheet_id="SHEET", tab="Tracks", status="ok")
    for fid, row_num, cells in rows:
        snapshot.rows[fid] = {"row_num": row_num, "cells": cells}
    return snapshot


def test_placeholder_is_a_separate_replacement_category():
    snapshot = _snapshot(
        [
            ("FID1", 2, {"genre": _cell("Unclassified", "present", 2, 2), "subgenre": _cell("", "confirmed_empty", 2, 3), "bpm": _cell("", "confirmed_empty", 2, 4), "key": _cell("", "confirmed_empty", 2, 5)}),
            ("FID2", 3, {"genre": _cell("Dance", "present", 3, 2), "subgenre": _cell("", "confirmed_empty", 3, 3), "bpm": _cell("", "confirmed_empty", 3, 4), "key": _cell("", "confirmed_empty", 3, 5)}),
        ]
    )
    records = [
        _record("FID1", genre="Hardstyle"),
        _record("FID2", genre="Hardstyle"),
    ]
    plan = build_live_field_plan(snapshot, records)
    placeholders = [item for item in plan["proposals"] if item.get("placeholder")]
    assert [item["file_id"] for item in placeholders] == ["FID1"]
    assert plan["counts"]["placeholder_write"] == 1
    # "Dance" is substantive, so it is held for review, not overwritten.
    holds = [hold for hold in plan["holds"] if hold["field"] == "genre"]
    assert [hold["reason"] for hold in holds] == ["unknown_origin_populated_value"]


def test_manual_lock_formula_and_protected_placeholder_are_preserved():
    snapshot = _snapshot(
        [
            ("LOCK", 2, {"genre": _cell("Unclassified", "present", 2, 2), "subgenre": _cell(), "bpm": _cell(), "key": _cell()}),
            ("FORM", 3, {"genre": _cell("Unclassified", "formula", 3, 2), "subgenre": _cell(), "bpm": _cell(), "key": _cell()}),
            ("PROT", 4, {"genre": _cell("Unclassified", "protected", 4, 2), "subgenre": _cell(), "bpm": _cell(), "key": _cell()}),
        ]
    )
    records = [
        _record("LOCK", genre="Hardstyle", lock_genre={"value": "Rawstyle"}),
        _record("FORM", genre="Hardstyle"),
        _record("PROT", genre="Hardstyle"),
    ]
    plan = build_live_field_plan(snapshot, records)
    reasons = {(hold["file_id"], hold["field"]): hold["reason"] for hold in plan["holds"]}
    assert reasons[("LOCK", "genre")] == "manual_authority"
    assert reasons[("FORM", "genre")] == "cell_is_formula"
    assert reasons[("PROT", "genre")] == "cell_is_protected"
    assert plan["counts"]["placeholder_write"] == 0


def test_placeholder_without_a_real_resolved_value_is_held():
    snapshot = _snapshot(
        [("FID1", 2, {"genre": _cell("Unclassified", "present", 2, 2), "subgenre": _cell(), "bpm": _cell(), "key": _cell()})]
    )
    plan = build_live_field_plan(snapshot, [_record("FID1", genre="Unclassified")])
    reasons = [hold["reason"] for hold in plan["holds"] if hold["field"] == "genre"]
    assert reasons == ["placeholder_without_resolved_value"]


def test_over_limit_plan_keeps_the_full_ledger():
    rows = [(f"FID{index:04d}", index + 2, {"bpm": _cell("", "confirmed_empty", index + 2, 4), "key": _cell(), "genre": _cell(), "subgenre": _cell()}) for index in range(60)]
    records = [_record(f"FID{index:04d}") for index in range(60)]
    plan = build_live_field_plan(_snapshot(rows), records, max_row_updates=25)
    assert plan["status"] == "over_limit"
    assert plan["proposed_row_updates"] == []
    assert len(plan["write_rows"]) == 60
    assert len(plan["ledger"]) >= 60
    assert plan["batch_estimate"] == 3
    assert plan["snapshot_fingerprint"]


def test_queue_covers_every_row_once_in_bounded_batches():
    rows = [(f"FID{index:04d}", index + 2, {"bpm": _cell("", "confirmed_empty", index + 2, 4), "key": _cell(), "genre": _cell(), "subgenre": _cell()}) for index in range(1106)]
    records = [_record(f"FID{index:04d}") for index in range(1106)]
    plan = build_live_field_plan(_snapshot(rows), records, max_row_updates=25)
    queue = build_batch_queue(plan, max_rows=25)
    assert queue["status"] == "queued"
    assert queue["counts"]["batches"] == 45
    assert queue["counts"]["rows"] == 1106
    assert all(batch["row_count"] <= 25 for batch in queue["batches"])
    queued_ids = [fid for batch in queue["batches"] for fid in batch["file_ids"]]
    assert len(queued_ids) == len(set(queued_ids)) == 1106
    assert queue["duplicate_rows"] == []
    assert queue["queue_sha256"]


def test_each_batch_payload_digest_matches_its_approved_digest():
    rows = [(f"FID{index}", index + 2, {"bpm": _cell("", "confirmed_empty", index + 2, 4), "key": _cell(), "genre": _cell(), "subgenre": _cell()}) for index in range(30)]
    records = [_record(f"FID{index}") for index in range(30)]
    plan = build_live_field_plan(_snapshot(rows), records, max_row_updates=25)
    queue = build_batch_queue(plan, max_rows=25)
    for batch in queue["batches"]:
        payload = batch_payload(queue, batch)
        assert payload["preview_sha256"] == batch["digest"]
        assert compute_batch_digest("SHEET", batch["rows"]) == batch["digest"]
        assert payload["selected_file_ids"] == sorted(batch["file_ids"])
        assert payload["max_row_updates"] == 25


def test_approval_binds_the_exact_queue_digest():
    rows = [(f"FID{index}", index + 2, {"bpm": _cell("", "confirmed_empty", index + 2, 4), "key": _cell(), "genre": _cell(), "subgenre": _cell()}) for index in range(30)]
    records = [_record(f"FID{index}") for index in range(30)]
    queue = build_batch_queue(build_live_field_plan(_snapshot(rows), records), max_rows=25)
    with pytest.raises(RuntimeError):
        approve_queue(queue, queue_sha256="not-the-digest")
    approval = approve_queue(queue, queue_sha256=queue["queue_sha256"])
    assert len(approval["batches"]) == 2
    assert approval["approval_sha256"]


def test_verified_batches_are_skipped_and_uncertain_batches_block_retry():
    rows = [(f"FID{index}", index + 2, {"bpm": _cell("", "confirmed_empty", index + 2, 4), "key": _cell(), "genre": _cell(), "subgenre": _cell()}) for index in range(50)]
    records = [_record(f"FID{index}") for index in range(50)]
    queue = build_batch_queue(build_live_field_plan(_snapshot(rows), records), max_rows=25)
    first, second = queue["batches"][0], queue["batches"][1]
    approval = approve_queue(queue, queue_sha256=queue["queue_sha256"])
    journal = [
        {"batch_id": first["batch_id"], "state": "verified", "digest": first["digest"], "file_ids": first["file_ids"]}
    ]
    states = {item["batch_id"]: item["state"] for item in classify_batches(queue, journal, approval=approval)}
    assert states[first["batch_id"]] == "skipped_already_verified"
    assert states[second["batch_id"]] == "pending"

    journal.append({"batch_id": second["batch_id"], "state": "started", "digest": second["digest"]})
    blocked = next_runnable_batch(queue, journal=journal, approval=approval)
    assert blocked["blocked_by"] == second["batch_id"]
    assert blocked["state"] == "uncertain"
    assert plan_resume(queue, journal, approval=approval)["needs_reconcile"] == [second["batch_id"]]


def test_changed_sheet_marks_every_batch_stale():
    rows = [(f"FID{index}", index + 2, {"bpm": _cell("", "confirmed_empty", index + 2, 4), "key": _cell(), "genre": _cell(), "subgenre": _cell()}) for index in range(5)]
    records = [_record(f"FID{index}") for index in range(5)]
    queue = build_batch_queue(build_live_field_plan(_snapshot(rows), records), max_rows=25)
    states = classify_batches(queue, [], current_snapshot_fingerprint="different")
    assert {item["state"] for item in states} == {"stale"}
    assert plan_resume(queue, [], current_snapshot_fingerprint="different")["stale"] == [queue["batches"][0]["batch_id"]]


def test_reconcile_counts_every_queued_row_once():
    rows = [(f"FID{index}", index + 2, {"bpm": _cell("", "confirmed_empty", index + 2, 4), "key": _cell(), "genre": _cell(), "subgenre": _cell()}) for index in range(30)]
    records = [_record(f"FID{index}") for index in range(30)]
    queue = build_batch_queue(build_live_field_plan(_snapshot(rows), records), max_rows=25)
    first = queue["batches"][0]
    # v2.2.6.1: a journal record is bound to a batch by its exact payload digest as well as its ID.
    journal = [
        {
            "batch_id": first["batch_id"],
            "digest": first["digest"],
            "state": "verified",
            "file_ids": first["file_ids"],
        }
    ]
    reconciled = reconcile_queue(queue, journal)
    assert reconciled["reconciled"] is True
    assert reconciled["counts"]["verified_rows"] == 25
    assert reconciled["counts"]["not_attempted_rows"] == 5
    assert reconciled["counts"]["queued_rows"] == 30
    # A record with no provable queue ownership and no payload digest is held, not counted.
    unscoped = reconcile_queue(
        queue, [{"batch_id": first["batch_id"], "state": "verified", "file_ids": first["file_ids"]}]
    )
    assert unscoped["counts"]["verified_rows"] == 0
    assert unscoped["held_legacy_records"] == 1


def test_batch_payload_executes_through_the_production_executor_with_readback(tmp_path):
    """The queue payload is accepted by the existing executor, verified, and never replayed.

    The transport is a clearly identified local fake: no Google client and no network.
    """
    from tests.test_v225_rc2_integration import FakeSheets, _setup, _track

    from musicvault.core.library_authority import load_authority_records
    from musicvault.core.sheet_live import execute_live_field_plan, read_sheet_snapshot

    config, db = _setup(tmp_path)
    _track(db, "FID1")
    sheets = FakeSheets()
    sheets.row(2, drive_id="FID1")

    snapshot = read_sheet_snapshot(sheets, config.sheet_id)
    loaded = load_authority_records(db, config, scope="all")
    plan = build_live_field_plan(snapshot, loaded["tracks"], max_row_updates=25)
    queue = build_batch_queue(plan, max_rows=25)
    assert queue["status"] == "queued"
    payload = batch_payload(queue, queue["batches"][0])

    execution = execute_live_field_plan(
        config, db, sheets, payload, confirm_sha256=payload["preview_sha256"]
    )
    assert execution["status"].startswith("applied")
    assert (execution.get("verification") or {}).get("status") == "verified"
    assert sheets.get_cell(2, 2) == "Hardstyle"
    assert sheets.get_cell(2, 4) == "150"

    replay = execute_live_field_plan(
        config, db, sheets, payload, confirm_sha256=payload["preview_sha256"]
    )
    assert replay["status"] == "already_applied_verified"
    assert replay["rows_updated"] == 0
    assert replay["cells_updated"] == 0


def test_selected_file_ids_make_one_pilot_batch_and_report_missing_ids():
    rows = [(f"FID{index}", index + 2, {"bpm": _cell("", "confirmed_empty", index + 2, 4), "key": _cell(), "genre": _cell(), "subgenre": _cell()}) for index in range(10)]
    records = [_record(f"FID{index}") for index in range(10)]
    plan = build_live_field_plan(_snapshot(rows), records)
    queue = build_batch_queue(plan, selected_file_ids=["FID1", "FID3", "ABSENT"], label="pilot")
    assert queue["counts"]["rows"] == 2
    assert queue["missing_selected_ids"] == ["ABSENT"]
    assert [batch["batch_id"] for batch in queue["batches"]] == ["pilot-b001"]
