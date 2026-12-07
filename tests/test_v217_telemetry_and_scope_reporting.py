"""v2.1.7 telemetry and scope reporting corrections (offline, synthetic).

Three device-evidence defects are pinned here:

* ``move-repair-membership`` reported ``would_update`` on every live target match, even after the
  local commit had already converged - so a completed pilot looked like outstanding repair work.
  The repair now compares stored root role, stored parent and ``root_membership`` with the verified
  remote parent and reports ``already_consistent`` when nothing is left to do.
* Inventory reconciliation did not state whether a count was a raw listing row or a unique Drive
  ID, so a raw/unique gap and a recursive/direct gap could be misread as missing or extra tracks.
* ``route-compare`` folded ``validation_not_eligible`` into "differing", which reads as a routing
  conflict when it is only a scope boundary.

Everything here is read-only and uses in-memory fakes; no Drive, Sheet or provider is contacted.
"""

from __future__ import annotations

import json

from musicvault.config import Config
from musicvault.core.drive_moves import repair_local_membership
from musicvault.core.inventory_reconcile import classify_source_membership
from musicvault.core.route_compare import compare_exports, divergence_class, summarize
from musicvault.db import Database
from musicvault.models import Track, TrackMetadata


# --------------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------------

class _ParentOnlyDrive:
    """Drive double that exposes live parents and refuses to move anything."""

    def __init__(self, parents):
        self.parents = {str(fid): list(ps) for fid, ps in parents.items()}
        self.move_calls = []

    def inspect_file(self, file_id):
        return {
            "id": file_id,
            "name": f"{file_id}.flac",
            "parents": list(self.parents.get(file_id) or []),
            "mimeType": "audio/flac",
            "trashed": False,
        }

    def move_file(self, *args, **kwargs):  # a repair must never reach this
        self.move_calls.append((args, kwargs))
        raise AssertionError("local membership repair must never repeat a Drive move")


def _config(tmp_path) -> Config:
    return Config(tmp_path)


def _track(db, fid, *, live_source, parent, configured_source=""):
    db.save_track(
        Track(
            fid,
            f"{fid}.flac",
            is_live_source=live_source,
            configured_source_id=configured_source,
            parent_id=parent,
            observed_parent_id=parent,
            metadata=TrackMetadata(version="v1", artist="Artist", title=fid, duration=200.0),
        )
    )


def _membership(db, role, root_id, fid, parent):
    with db._get_connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO root_membership VALUES (?, ?, ?, ?, ?, 0, 0)",
            (role, root_id, fid, parent, json.dumps([f"{fid}.flac"])),
        )


def _journal(db, fid, *, source_parent, destination_parent, local_membership=None):
    item = {
        "file_id": fid,
        "name": f"{fid}.flac",
        "state": "moved",
        "source_parent_id": source_parent,
        "destination_parent_id": destination_parent,
        "original_parents": [source_parent],
    }
    if local_membership is not None:
        item["local_membership"] = local_membership
    manifest_id = f"drive_move_{fid}"
    db.save_rollback_manifest(
        manifest_id,
        "applied",
        {"kind": "drive_move_execution", "status": "applied", "items": {fid: item}},
    )
    return manifest_id


# --------------------------------------------------------------------------------------------
# 1. move-repair-membership telemetry
# --------------------------------------------------------------------------------------------

def test_committed_move_reports_already_consistent_not_would_update(tmp_path):
    """The pilot symptom: journal moved, local commit done, live parent correct."""
    cfg = _config(tmp_path)
    db = Database(cfg.db_path)
    _track(db, "s0", live_source=False, parent=cfg.vault_folder_id)
    _membership(db, "destination", cfg.vault_folder_id, "s0", cfg.vault_folder_id)
    manifest = _journal(
        db,
        "s0",
        source_parent=cfg.source_folder_id,
        destination_parent=cfg.vault_folder_id,
        local_membership="updated",
    )
    drive = _ParentOnlyDrive({"s0": [cfg.vault_folder_id]})

    report = repair_local_membership(cfg, db, drive, manifest)

    assert report["read_only"] is True
    assert report["counts"]["already_consistent"] == 1
    assert report["counts"]["would_update"] == 0
    assert report["counts"]["updated"] == 0
    assert report["rows"][0]["status"] == "already_consistent"
    assert report["rows"][0]["local_state"] == "consistent"
    assert drive.move_calls == []


def test_apply_on_an_already_consistent_journal_is_idempotent_and_local_only(tmp_path):
    """A journal marker written by an interrupted run converges without touching local rows."""
    cfg = _config(tmp_path)
    db = Database(cfg.db_path)
    _track(db, "s0", live_source=False, parent=cfg.vault_folder_id)
    _membership(db, "destination", cfg.vault_folder_id, "s0", cfg.vault_folder_id)
    manifest = _journal(
        db,
        "s0",
        source_parent=cfg.source_folder_id,
        destination_parent=cfg.vault_folder_id,
    )
    drive = _ParentOnlyDrive({"s0": [cfg.vault_folder_id]})

    before = db.get_inventory_summary()
    applied = repair_local_membership(cfg, db, drive, manifest, apply=True)
    after = db.get_inventory_summary()

    assert applied["counts"]["already_consistent"] == 1
    assert applied["counts"]["updated"] == 0
    assert applied["mutations_performed"] is True
    assert before["destination_tracks"] == after["destination_tracks"] == 1
    assert before["source_membership_tracks"] == after["source_membership_tracks"] == 0
    journal = db.get_rollback_manifest(manifest)
    assert journal["items"]["s0"]["local_membership"] == "updated"
    assert drive.move_calls == []


def test_genuine_repair_still_reports_would_update_then_updates(tmp_path):
    """The real repair case (crash before the local commit) must keep working."""
    cfg = _config(tmp_path)
    db = Database(cfg.db_path)
    _track(db, "s0", live_source=True, parent=cfg.source_folder_id, configured_source=cfg.source_folder_id)
    _membership(db, "source", cfg.source_folder_id, "s0", cfg.source_folder_id)
    manifest = _journal(
        db,
        "s0",
        source_parent=cfg.source_folder_id,
        destination_parent=cfg.vault_folder_id,
        local_membership="failed",
    )
    drive = _ParentOnlyDrive({"s0": [cfg.vault_folder_id]})

    dry = repair_local_membership(cfg, db, drive, manifest)
    assert dry["counts"]["would_update"] == 1
    assert dry["counts"]["already_consistent"] == 0
    assert dry["rows"][0]["local_state"] == "needs_repair"
    assert db.get_inventory_summary()["destination_tracks"] == 0

    applied = repair_local_membership(cfg, db, drive, manifest, apply=True)
    assert applied["counts"]["updated"] == 1
    assert db.get_inventory_summary()["destination_tracks"] == 1
    assert drive.move_calls == []

    again = repair_local_membership(cfg, db, drive, manifest)
    assert again["counts"]["already_consistent"] == 1
    assert again["counts"]["would_update"] == 0


def test_ambiguous_stored_membership_is_a_conflict_not_a_repair(tmp_path):
    cfg = _config(tmp_path)
    db = Database(cfg.db_path)
    _track(db, "s0", live_source=True, parent=cfg.source_folder_id, configured_source=cfg.source_folder_id)
    # Both roles for one ID: never resolved automatically.
    _membership(db, "source", cfg.source_folder_id, "s0", cfg.source_folder_id)
    _membership(db, "destination", cfg.vault_folder_id, "s0", cfg.vault_folder_id)
    manifest = _journal(
        db,
        "s0",
        source_parent=cfg.source_folder_id,
        destination_parent=cfg.vault_folder_id,
    )
    drive = _ParentOnlyDrive({"s0": [cfg.vault_folder_id]})

    report = repair_local_membership(cfg, db, drive, manifest)
    assert report["counts"]["conflict"] == 1
    assert report["counts"]["would_update"] == 0
    assert "ambiguous" in report["rows"][0]["detail"]

    applied = repair_local_membership(cfg, db, drive, manifest, apply=True)
    assert applied["counts"]["conflict"] == 1
    assert db.get_inventory_summary()["destination_tracks"] == 1  # untouched
    assert drive.move_calls == []


def test_missing_local_record_is_unknown_not_a_repair(tmp_path):
    cfg = _config(tmp_path)
    db = Database(cfg.db_path)
    manifest = _journal(
        db,
        "ghost",
        source_parent=cfg.source_folder_id,
        destination_parent=cfg.vault_folder_id,
    )
    drive = _ParentOnlyDrive({"ghost": [cfg.vault_folder_id]})

    report = repair_local_membership(cfg, db, drive, manifest)
    assert report["counts"]["unknown_state"] == 1
    assert report["counts"]["would_update"] == 0
    assert report["counts"]["already_consistent"] == 0


# --------------------------------------------------------------------------------------------
# 2. Inventory reconcile semantics
# --------------------------------------------------------------------------------------------

class _ListingDrive:
    """Fallback-shape Drive double: direct children plus nested folders, with duplicates allowed."""

    def __init__(self, direct_items, nested, extra_parents=None):
        self.direct_items = direct_items
        self.nested = nested
        self.extra_parents = extra_parents or {}

    def list_audio_children(self, folder_id):
        return [dict(item, parents=[folder_id]) for item in self.direct_items if item["parent"] == folder_id]

    def get_children_folders(self, folder_id):
        return {name: list(ids) for name, ids in self.nested.get(folder_id, {}).items()}

    def inspect_file(self, file_id):
        info = self.extra_parents.get(file_id)
        if info is None:
            return {"id": file_id, "name": f"{file_id}.flac", "parents": [], "mimeType": "audio/flac", "trashed": False}
        return {"id": file_id, "name": info.get("name", f"{file_id}.flac"), "parents": list(info.get("parents") or []),
                "mimeType": info.get("mimeType", "audio/flac"), "trashed": bool(info.get("trashed"))}


def _inv_track(db, fid, cfg):
    _track(db, fid, live_source=True, parent=cfg.source_folder_id, configured_source=cfg.source_folder_id)


def test_recursive_and_direct_scopes_are_reported_separately(tmp_path):
    cfg = _config(tmp_path)
    db = Database(cfg.db_path)
    for fid in ("A1", "N1", "GONE"):
        _inv_track(db, fid, cfg)

    direct = [{"id": "A1", "name": "A1.flac", "parent": cfg.source_folder_id}]
    nested = {cfg.source_folder_id: {"SUB": ["SUB1"]}, "SUB1": {}}
    drive = _ListingDrive(direct, nested)
    # N1 lives in the nested folder, so expose it there through the walk.
    drive.list_audio_children = lambda folder_id: (
        [{"id": "N1", "name": "N1.flac", "mimeType": "audio/flac", "parents": [folder_id]}]
        if folder_id == "SUB1"
        else [dict(item, mimeType="audio/flac", parents=[folder_id]) for item in direct if item["parent"] == folder_id]
    )

    report = classify_source_membership(db, cfg, drive)
    counts = report["counts"]

    assert counts["direct_listing_audio_items"] == 1
    assert counts["recursive_listing_audio_items"] == 2
    assert counts["matched_direct"] == 1
    assert counts["matched_recursive_only"] == 1
    assert counts["inventory_not_listed_total"] == 2  # N1 (nested) + GONE
    assert counts["listing_scope_counts"]["source_recursive_only"] == 1
    assert counts["reconciled"] is True
    assert report["move_authorized"] is False and report["write_performed"] is False


def test_raw_listing_rows_are_distinguished_from_unique_ids(tmp_path):
    cfg = _config(tmp_path)
    db = Database(cfg.db_path)
    _inv_track(db, "A1", cfg)

    duplicate = [
        {"id": "A1", "name": "A1.flac", "parent": cfg.source_folder_id},
        {"id": "A1", "name": "A1.flac", "parent": cfg.source_folder_id},
        {"id": "LISTED", "name": "LISTED.flac", "parent": cfg.source_folder_id},
    ]
    drive = _ListingDrive(duplicate, {cfg.source_folder_id: {}})

    report = classify_source_membership(db, cfg, drive)
    counts = report["counts"]

    assert counts["direct_listing_rows_raw"] == 3
    assert counts["direct_listing_audio_items"] == 2  # A1 and LISTED, deduplicated
    assert counts["direct_listing_duplicate_rows"] == 1
    assert counts["listed_not_in_inventory_total"] == 1
    assert counts["inventory_not_listed_total"] == 0
    assert counts["reconciled"] is True
    assert "unique Drive IDs" in report["enumeration_semantics"]["raw_vs_unique"]
    # A raw/unique gap never becomes an inventory change or an extra track.
    assert counts["inventory_source_tracks"] == 1
    assert report["write_performed"] is False


# --------------------------------------------------------------------------------------------
# 3. route-compare: scope boundary vs divergence
# --------------------------------------------------------------------------------------------

def test_validation_not_eligible_is_not_counted_as_a_divergence():
    validation = {
        "records": [
            {"file_id": "a", "parent_route_eligible": True, "accepted_parent": "Hardstyle"},
            {"file_id": "b", "parent_route_eligible": True, "accepted_parent": "Techno"},
            {"file_id": "c", "parent_route_eligible": False},
            {"file_id": "d", "parent_route_eligible": True, "accepted_parent": "Hardcore"},
        ]
    }
    plan = {
        "items": [{"file_id": "a", "destination_name": "Hardstyle"}],
        "parent_route_preview": {"proposals": [{"file_id": "b", "parent_genre": "Techno"}]},
        "holds": [{"file_id": "d", "reason": "missing_genre_evidence"}],
    }

    report = compare_exports(validation, plan)
    counts = report["counts"]
    divergence = report["divergence"]

    assert counts["consistent"] == 2
    assert counts["differing"] == 2  # c (ineligible) + d (planner hold)
    assert counts["planner_holds"] == 1
    assert counts["not_a_divergence"] == 1
    assert counts["unexplained_divergence"] == 0
    assert divergence["outside_validation_routing_scope"] == 1
    assert divergence["planner_holds"] == {"planner_missing_parent": 1}
    assert divergence["unexplained_total"] == 0

    lines = list(summarize(report))
    joined = "\n".join(lines)
    assert "not a divergence (scope boundaries)" in joined
    assert "planner holds: 1" in joined
    assert "planner_missing_parent: 1" in joined
    assert "conflict" not in joined.lower()


def test_only_scope_boundaries_reports_no_routing_divergence():
    validation = {"records": [{"file_id": "c", "parent_route_eligible": False}]}
    plan = {"items": [], "holds": [], "parent_route_preview": {"proposals": []}}

    report = compare_exports(validation, plan)
    assert report["counts"]["planner_holds"] == 0
    assert report["counts"]["unexplained_divergence"] == 0
    assert report["divergence"]["outside_validation_routing_scope"] == 1
    assert "no routing divergence" in "\n".join(summarize(report))


def test_divergence_class_keeps_scope_boundaries_out_of_conflicts():
    assert divergence_class("consistent") == "consistent"
    assert divergence_class("validation_not_eligible") == "outside_validation_routing_scope"
    assert divergence_class("not_in_live_plan_scope") == "outside_live_plan_scope"
    assert divergence_class("planner_missing_parent") == "planner_hold"
    assert divergence_class("something_else") == "unexplained_divergence"
