"""
Regression tests for the v2.0.7 Sheets apply/rollback lifecycle patch.

The reported defect: apply a preview, roll it back successfully, then apply again and be told
``already_applied`` because the durable marker was keyed only on the content digest. These tests pin
the corrected behaviour:

* a verified rollback releases the content for a *fresh* approval, and the original approval can
  never be replayed;
* a regenerated preview of identical content cannot duplicate an apply that still stands;
* a crash before or after the remote mutation is reconciled from the cells, never replayed;
* a partial remote write resumes only the missing cells;
* failed/partial/unverified rollbacks block re-apply until they are resolved;
* rollback never discards intervening manual edits without an explicit override.

All Sheets calls are served by an in-memory fake; no network and no real spreadsheet is involved.
"""
import copy
import uuid

import pytest

from musicvault.core.sheets_sync import (
    APPLY_MARKER_KIND,
    APPLY_STATE_IN_PROGRESS,
    APPLY_STATE_ROLLBACK_FAILED,
    APPLY_STATE_ROLLBACK_PARTIAL,
    APPLY_STATE_ROLLED_BACK,
    APPLY_STATE_ROLLED_BACK_UNVERIFIED,
    _apply_cells,
    apply_marker_id,
    execute_approved_tracks_writes,
    rollback_sheets_manifest,
)
from tests.test_v207_sheets_pilot import (
    FakeTracksSheet,
    _preview,
    _seed_eligible_tracks,
    _setup,
    _sheet_rows,
)


class LifecycleSheet(FakeTracksSheet):
    """In-memory Tracks tab with injectable transport failures and read-back degradation."""

    def __init__(self, rows, **kwargs):
        super().__init__(rows, **kwargs)
        self.fail_write = False
        self.ignore_writes = False
        self.blind = False
        self.blind_after_write = False

    def read_values(self, sid, rng):
        if self.blind:
            return [["stale"], ["grid"]]
        return super().read_values(sid, rng)

    def batch_read_values(self, sid, ranges):
        if self.blind:
            return [[["stale"], ["grid"]] for _ in ranges]
        return super().batch_read_values(sid, ranges)

    def batch_write_values_raw(self, sid, data):
        if self.fail_write:
            raise TimeoutError("simulated Sheets transport failure")
        if self.ignore_writes:
            self.write_calls += 1
            return {}
        result = super().batch_write_values_raw(sid, data)
        if self.blind_after_write:
            self.blind = True
        return result


def _apply(cfg, db, sheet, preview):
    return execute_approved_tracks_writes(cfg, db, sheet, preview, preview["preview_sha256"])


def _fresh_approval(preview):
    """A genuinely fresh preview artifact whose approved content is byte-for-byte identical."""
    out = copy.deepcopy(preview)
    out["approval_id"] = uuid.uuid4().hex
    return out


def test_apply_duplicate_rollback_then_fresh_approval_reapplies(tmp_path, monkeypatch):
    """The reported scenario: a verified rollback must not permanently consume the preview content."""
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed_eligible_tracks(db, 2)
    preview, _rows = _preview(cfg, db, entries)
    sheet = LifecycleSheet(_sheet_rows(entries))

    first = _apply(cfg, db, sheet, preview)
    assert first["status"] == "applied_verified"
    writes_after_first = sheet.write_calls

    duplicate = _apply(cfg, db, sheet, preview)
    assert duplicate["status"] == "already_applied_verified"
    assert sheet.write_calls == writes_after_first

    rolled_back = rollback_sheets_manifest(cfg, db, sheet, first["manifest_id"])
    assert rolled_back["status"] == "rolled_back"
    assert rolled_back["state"] == APPLY_STATE_ROLLED_BACK
    assert rolled_back["verification"]["status"] == "verified"
    assert sheet.cell(2, 2) == "Unclassified"

    # The consumed approval cannot be replayed, with or without a fresh apply in between.
    with pytest.raises(RuntimeError, match="already applied and rolled back"):
        _apply(cfg, db, sheet, preview)

    fresh = _fresh_approval(preview)
    assert fresh["preview_sha256"] == preview["preview_sha256"]  # identical content
    assert fresh["approval_id"] != preview["approval_id"]  # distinct execution identity

    writes_before_reapply = sheet.write_calls
    reapplied = _apply(cfg, db, sheet, fresh)
    assert reapplied["status"] == "applied_verified"
    assert reapplied["approval_id"] == fresh["approval_id"]
    assert sheet.cell(2, 2) == "Hardstyle"
    assert sheet.write_calls == writes_before_reapply + 1

    # Repeating the new, standing approval is still a no-op.
    again = _apply(cfg, db, sheet, fresh)
    assert again["status"] == "already_applied_verified"
    assert sheet.write_calls == writes_before_reapply + 1


def test_regenerated_preview_cannot_duplicate_a_standing_apply(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed_eligible_tracks(db, 1)
    preview, _rows = _preview(cfg, db, entries)
    sheet = LifecycleSheet(_sheet_rows(entries))

    first = _apply(cfg, db, sheet, preview)
    assert first["status"] == "applied_verified"
    writes = sheet.write_calls

    # Same approved content, different execution identity: refused explicitly.
    with pytest.raises(RuntimeError, match="already applied under a different approval"):
        _apply(cfg, db, sheet, _fresh_approval(preview))

    # A genuinely regenerated preview is a different artifact (review timestamps differ); the
    # optimistic drift check still prevents a duplicate write.
    regenerated, _rows = _preview(cfg, db, entries)
    assert regenerated["approval_id"] != preview["approval_id"]
    if regenerated["preview_sha256"] != preview["preview_sha256"]:
        with pytest.raises(RuntimeError, match="Drift Detected"):
            _apply(cfg, db, sheet, regenerated)
    assert sheet.write_calls == writes


def test_legacy_marker_still_blocks_a_duplicate_apply(tmp_path, monkeypatch):
    """A v2.0.7 marker has no approval id; it must still prevent a duplicate write."""
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed_eligible_tracks(db, 1)
    preview, _rows = _preview(cfg, db, entries)
    sheet = LifecycleSheet(_sheet_rows(entries))

    first = _apply(cfg, db, sheet, preview)
    marker_id = apply_marker_id(preview["preview_sha256"])
    db.save_rollback_manifest(
        marker_id,
        "applied",
        {
            "kind": APPLY_MARKER_KIND,
            "manifest_id": first["manifest_id"],
            "preview_sha256": preview["preview_sha256"],
            "verification": {"status": "verified"},
        },
    )
    writes = sheet.write_calls

    with pytest.raises(RuntimeError, match="legacy marker"):
        _apply(cfg, db, sheet, _fresh_approval(preview))
    assert sheet.write_calls == writes


def test_crash_after_remote_mutation_recovers_without_a_second_write(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed_eligible_tracks(db, 2)
    preview, _rows = _preview(cfg, db, entries)
    sheet = LifecycleSheet(_sheet_rows(entries))

    first = _apply(cfg, db, sheet, preview)
    assert first["status"] == "applied_verified"
    writes = sheet.write_calls

    # Simulate a crash after the remote write but before the local completion was recorded.
    marker_id = apply_marker_id(preview["preview_sha256"])
    record = db.get_rollback_manifest(marker_id) or {}
    record["state"] = APPLY_STATE_IN_PROGRESS
    db.save_rollback_manifest(marker_id, APPLY_STATE_IN_PROGRESS, record)

    recovered = _apply(cfg, db, sheet, preview)
    assert recovered["status"] == "applied_verified_recovered"
    assert recovered["verification"]["status"] == "verified"
    assert sheet.write_calls == writes  # nothing was written twice
    assert db.get_rollback_manifest(marker_id)["state"] == "applied"


def test_interrupted_partial_write_resumes_only_the_missing_cells(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed_eligible_tracks(db, 1)
    preview, _rows = _preview(cfg, db, entries)
    sheet = LifecycleSheet(_sheet_rows(entries))
    cells = _apply_cells(preview["proposed_row_updates"], preview["header_writes"])
    assert len(cells) > 2
    marker_id = apply_marker_id(preview["preview_sha256"])
    db.save_rollback_manifest(
        marker_id,
        APPLY_STATE_IN_PROGRESS,
        {
            "kind": APPLY_MARKER_KIND,
            "state": APPLY_STATE_IN_PROGRESS,
            "preview_sha256": preview["preview_sha256"],
            "current_approval_id": preview["approval_id"],
            "manifest_id": "sheets_tracks_interrupted",
            "spreadsheet_id": cfg.sheet_id,
            "cells": cells,
        },
    )
    # Half of the mutation landed before the process died.
    applied_cell = cells[0]
    sheet.batch_write_values_raw(cfg.sheet_id, [{"range": applied_cell["range"], "values": [[applied_cell["after"]]]}])
    manual_writes = sheet.cell_writes

    resumed = _apply(cfg, db, sheet, preview)

    assert resumed["status"] == "applied_verified_recovered_partial"
    assert sheet.cell_writes - manual_writes == len(cells) - 1
    assert db.get_rollback_manifest(marker_id)["state"] == "applied"


def test_failed_rollback_blocks_reapply_and_can_be_retried(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed_eligible_tracks(db, 1)
    preview, _rows = _preview(cfg, db, entries)
    sheet = LifecycleSheet(_sheet_rows(entries))

    first = _apply(cfg, db, sheet, preview)
    marker_id = apply_marker_id(preview["preview_sha256"])

    sheet.fail_write = True
    with pytest.raises(RuntimeError, match="rollback failed"):
        rollback_sheets_manifest(cfg, db, sheet, first["manifest_id"])
    assert db.get_rollback_manifest(marker_id)["state"] == APPLY_STATE_ROLLBACK_FAILED

    with pytest.raises(RuntimeError, match="rollback for this exact content"):
        _apply(cfg, db, sheet, _fresh_approval(preview))

    sheet.fail_write = False
    retried = rollback_sheets_manifest(cfg, db, sheet, first["manifest_id"])
    assert retried["status"] == "rolled_back"
    assert db.get_rollback_manifest(marker_id)["state"] == APPLY_STATE_ROLLED_BACK

    assert _apply(cfg, db, sheet, _fresh_approval(preview))["status"] == "applied_verified"


def test_rollback_verification_mismatch_is_partial_and_blocks_reapply(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed_eligible_tracks(db, 1)
    preview, _rows = _preview(cfg, db, entries)
    sheet = LifecycleSheet(_sheet_rows(entries))

    first = _apply(cfg, db, sheet, preview)
    marker_id = apply_marker_id(preview["preview_sha256"])

    sheet.ignore_writes = True  # the restore request "succeeds" but the cells do not change
    result = rollback_sheets_manifest(cfg, db, sheet, first["manifest_id"])

    assert result["status"] == "rolled_back_verification_mismatch"
    assert result["state"] == APPLY_STATE_ROLLBACK_PARTIAL
    assert db.get_rollback_manifest(marker_id)["state"] == APPLY_STATE_ROLLBACK_PARTIAL
    assert result["verification"]["mismatched_count"] >= 1

    with pytest.raises(RuntimeError, match="rollback for this exact content"):
        _apply(cfg, db, sheet, _fresh_approval(preview))


def test_unverified_rollback_does_not_permit_reapply(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed_eligible_tracks(db, 1)
    preview, _rows = _preview(cfg, db, entries)
    sheet = LifecycleSheet(_sheet_rows(entries))

    first = _apply(cfg, db, sheet, preview)
    marker_id = apply_marker_id(preview["preview_sha256"])

    sheet.blind_after_write = True  # read-back degrades exactly when the rollback write lands
    result = rollback_sheets_manifest(cfg, db, sheet, first["manifest_id"])

    assert result["status"] == "rolled_back_unverified"
    assert db.get_rollback_manifest(marker_id)["state"] == APPLY_STATE_ROLLED_BACK_UNVERIFIED

    sheet.blind = False
    with pytest.raises(RuntimeError, match="could not be verified"):
        _apply(cfg, db, sheet, _fresh_approval(preview))


def test_rollback_refuses_to_overwrite_manual_edits_without_explicit_review(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed_eligible_tracks(db, 1)
    preview, _rows = _preview(cfg, db, entries)
    sheet = LifecycleSheet(_sheet_rows(entries))

    first = _apply(cfg, db, sheet, preview)
    sheet.grid[1][2] = "Human Reviewed"

    with pytest.raises(RuntimeError, match="edited after the apply"):
        rollback_sheets_manifest(cfg, db, sheet, first["manifest_id"])
    assert sheet.cell(2, 2) == "Human Reviewed"

    forced = rollback_sheets_manifest(
        cfg, db, sheet, first["manifest_id"], allow_manual_edit_overwrite=True
    )
    assert forced["status"] == "rolled_back"
    assert sheet.cell(2, 2) == "Unclassified"


def test_row_cap_is_a_default_not_a_hidden_hard_clamp(tmp_path, monkeypatch):
    """A later rollout may exceed 25 explicitly, but only with an artifact approved at that size."""
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed_eligible_tracks(db, 30)
    preview, _rows = _preview(cfg, db, entries, max_row_updates=30)
    assert len(preview["proposed_row_updates"]) == 30
    sheet = LifecycleSheet(_sheet_rows(entries))

    with pytest.raises(RuntimeError, match="limit is 25"):
        _apply(cfg, db, sheet, preview)
    assert sheet.write_calls == 0

    applied = execute_approved_tracks_writes(
        cfg, db, sheet, preview, preview["preview_sha256"], max_row_updates=30
    )
    assert applied["status"] == "applied_verified"
    assert applied["rows_updated"] == 30


def test_rollback_is_idempotent_after_verification(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    entries = _seed_eligible_tracks(db, 1)
    preview, _rows = _preview(cfg, db, entries)
    sheet = LifecycleSheet(_sheet_rows(entries))

    first = _apply(cfg, db, sheet, preview)
    rollback_sheets_manifest(cfg, db, sheet, first["manifest_id"])
    writes = sheet.write_calls

    again = rollback_sheets_manifest(cfg, db, sheet, first["manifest_id"])
    assert again["status"] == "already_rolled_back"
    assert again["cells_restored"] == 0
    assert sheet.write_calls == writes
