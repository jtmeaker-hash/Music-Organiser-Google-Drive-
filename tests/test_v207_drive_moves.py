"""
v2.0.7 Drive move workflow tests.

Every Drive call is faked: these tests never construct a Google client and never touch the network.
They cover the guarantees that make a production move pilot defensible:

- a plan is digest-bound, read-only by default, and only contains corroborated destinations;
- a provisional (single-source) route can never become an executable item;
- execution revalidates file identity and destination immediately before mutation;
- transport ambiguity is reconciled against actual server state instead of being retried blindly;
- a repeat or resumed run is idempotent, and a systemic authorization error stops the batch;
- rollback is a separate approved plan that refuses to touch files whose state changed.
"""
from pathlib import Path

import pytest

from musicvault.config import Config
from musicvault.core.drive_moves import (
    MAX_PLAN_ITEMS,
    build_move_plan,
    compute_plan_sha256,
    compute_rollback_sha256,
    execute_move_plan,
    rollback_move_plan,
)
from musicvault.core.inventory import scan_root
from musicvault.db import Database
from musicvault.models import Candidate, TrackMetadata
from musicvault.services.drive import DriveService

VAULT_HS = "VAULT_HS"


class FakeDrive:
    """Minimal in-memory Drive with the same surface the move workflow uses."""

    def __init__(self, config, items, folders=None):
        self.source = config.source_folder_id
        self.vault = config.vault_folder_id
        self.items = {str(i["id"]): {"id": str(i["id"]), "name": i["name"], "parents": list(i["parents"])} for i in items}
        self.folders = {"Hardstyle": [VAULT_HS]} if folders is None else folders
        self.move_calls = []
        self.behaviour = {}          # file_id -> ok | raise_before | raise_after | permission
        self.inspect_fail_once = set()
        self.fail_readback_after_move = set()

    # --- inventory -----------------------------------------------------------------
    def scan_inventory(self, root):
        if root != self.source:
            return
        for it in self.items.values():
            yield {
                "id": it["id"],
                "name": it["name"],
                "parents": list(it["parents"]),
                "scanned_parent": root,
                "md5Checksum": "v1",
            }

    def list_audio_children(self, parent_id):
        return [
            {"id": it["id"], "name": it["name"], "mimeType": "audio/flac", "parents": list(it["parents"])}
            for it in self.items.values()
            if parent_id in it["parents"]
        ]

    def get_children_folders(self, root):
        return {name: list(ids) for name, ids in self.folders.items()}

    # --- file operations -----------------------------------------------------------
    def inspect_file(self, file_id):
        if file_id in self.inspect_fail_once:
            self.inspect_fail_once.discard(file_id)
            raise TimeoutError("simulated readback timeout")
        it = self.items[file_id]
        return {"id": it["id"], "name": it["name"], "parents": list(it["parents"]), "mimeType": "audio/flac", "trashed": False}

    def move_file(self, file_id, new_parent_id, old_parent_id, allow_live_writes=False):
        if not allow_live_writes:
            raise RuntimeError("live moves disabled")
        mode = self.behaviour.get(file_id, "ok")
        if mode == "permission":
            raise PermissionError("403 insufficient permissions")
        if mode == "raise_before":
            raise RuntimeError("simulated transport failure")
        it = self.items[file_id]
        if old_parent_id not in it["parents"]:
            raise RuntimeError("source parent mismatch")
        self.move_calls.append((file_id, new_parent_id, old_parent_id))
        it["parents"] = [p for p in it["parents"] if p != old_parent_id] + [new_parent_id]
        if file_id in self.fail_readback_after_move:
            self.fail_readback_after_move.discard(file_id)
            self.inspect_fail_once.add(file_id)
        if mode == "raise_after":
            raise TimeoutError("server applied the change but the response was lost")
        return {"id": file_id, "name": it["name"], "parents": list(it["parents"])}


def _candidates(kind):
    if kind == "corroborated":
        return [
            Candidate("MusicBrainz", "Title", ["Artist"], duration=180.0, genre=["Hardstyle"],
                      verification="Duration supported", source_family="musicbrainz"),
            Candidate("Discogs release", "Title", ["Artist"], duration=180.0, genre=["Hardstyle"],
                      verification="Duration supported", source_family="discogs"),
        ]
    if kind == "provisional":
        return [
            Candidate(
                "HDRR",
                "Title",
                ["Artist"],
                genre=["Euphoric Hardstyle"],
                verification="Text only",
                source_family="hdrr",
                match_confidence="exact",
                genre_evidence_kind="recording_specific",
                source_metadata={"genre_provenance_status": "track_level_catalogue_genre"},
            )
        ]
    return []


def _setup(tmp_path, item_ids, kind_map=None, folders=None):
    config = Config(tmp_path)
    db = Database(config.db_path)
    items = [
        {"id": fid, "name": f"Artist - Title {n}.flac", "parents": [config.source_folder_id]}
        for n, fid in enumerate(item_ids)
    ]
    drive = FakeDrive(config, items, folders=folders)
    scan_root(db, drive, config.source_folder_id, "source")
    scan_root(db, drive, config.vault_folder_id, "destination")
    for n, fid in enumerate(item_ids):
        kind = (kind_map or {}).get(fid, "corroborated")
        db.update_hydration_result(
            fid, "success", "v1", method="filename_hint",
            metadata=TrackMetadata(version="v1", artist="Artist", title=f"Title {n}", duration=180.0),
        )
        cands = [
            Candidate(c.provider, f"Title {n}", c.artists, duration=c.duration, genre=c.genre,
                      verification=c.verification, source_family=c.source_family,
                      match_confidence=c.match_confidence, genre_evidence_kind=c.genre_evidence_kind,
                      source_metadata=dict(c.source_metadata))
            for c in _candidates(kind)
        ]
        db.update_research_result(
            fid, status="success", version="v1", candidates=cands,
            provider_calls={"_meta": {"lookup_complete": True}}, research_incomplete=False,
        )
    return config, db, drive


def _plan(config, db, drive, **kwargs):
    return build_move_plan(
        db, config, drive,
        source_folder_id=config.source_folder_id,
        vault_folder_id=config.vault_folder_id,
        **kwargs,
    )


# --- Plan construction -------------------------------------------------------------------------


def test_plan_contains_only_corroborated_items_and_stays_read_only(tmp_path):
    config, db, drive = _setup(tmp_path, ["f_good"])
    plan = _plan(config, db, drive)
    assert plan["mode"] == "drive_move_plan"
    assert plan["move_authorized"] is False and plan["executable"] is False
    assert [i["file_id"] for i in plan["items"]] == ["f_good"]
    item = plan["items"][0]
    assert item["source_parent_id"] == config.source_folder_id
    assert item["destination_parent_id"] == VAULT_HS
    assert item["evidence"]["genre_confidence"] == "HIGH"
    assert plan["plan_sha256"] == compute_plan_sha256(plan)
    assert drive.move_calls == []


def test_provisional_single_source_route_is_never_an_item(tmp_path):
    config, db, drive = _setup(tmp_path, ["f_prov"], {"f_prov": "provisional"})
    plan = _plan(config, db, drive)
    assert plan["items"] == []
    reasons = {h["reason"] for h in plan["holds"]}
    assert "provisional_requires_track_review" in reasons
    assert plan["counts"]["executable_items"] == 0


def test_missing_and_ambiguous_destination_folders_are_holds(tmp_path):
    config, db, drive = _setup(tmp_path, ["f_one"], folders={"Techno": ["V_TECH"]})
    plan = _plan(config, db, drive)
    assert plan["items"] == []
    assert plan["holds"][0]["reason"] == "missing_destination_folder"

    config2, db2, drive2 = _setup(tmp_path / "dup", ["f_two"], folders={"Hardstyle": ["A", "B"]})
    plan2 = _plan(config2, db2, drive2)
    assert plan2["items"] == []
    assert plan2["holds"][0]["reason"] == "ambiguous_destination_folder"


def test_already_correct_file_is_an_auditable_noop(tmp_path):
    config, db, drive = _setup(tmp_path, ["f_done"])
    # A Drive file may legitimately have several parents: still a source child, already in the Vault.
    drive.items["f_done"]["parents"] = [config.source_folder_id, VAULT_HS]
    plan = _plan(config, db, drive)
    assert plan["items"] == []
    assert [i["file_id"] for i in plan["already_correct"]] == ["f_done"]
    assert plan["already_correct"][0]["destination_parent_id"] == VAULT_HS


def test_unknown_parent_and_unknown_inventory_are_holds(tmp_path, monkeypatch):
    config, db, drive = _setup(tmp_path, ["f_odd"])
    # A defensive path: the listing must never return a file whose parents exclude the scope root.
    original = drive.list_audio_children
    monkeypatch.setattr(
        drive,
        "list_audio_children",
        lambda parent: [dict(c, parents=["SOME_OTHER_FOLDER"]) for c in original(parent)],
    )
    plan = _plan(config, db, drive)
    assert plan["holds"][0]["reason"] == "unexpected_parent"

    drive.items["orphan"] = {"id": "orphan", "name": "Artist - Orphan.flac", "parents": [config.source_folder_id]}
    plan2 = _plan(config, db, drive)
    assert any(h["reason"] == "not_in_inventory" and h["file_id"] == "orphan" for h in plan2["holds"])


def test_destination_allowlist_and_scope_escape_are_refused(tmp_path):
    config, db, drive = _setup(tmp_path, ["f_good"])
    plan = _plan(config, db, drive, allowlist_folder_ids=["SOME_OTHER_VAULT_FOLDER"])
    assert plan["items"] == []
    assert plan["holds"][0]["reason"] == "destination_not_allowlisted"

    with pytest.raises(ValueError):
        build_move_plan(
            db, config, drive,
            source_folder_id=config.source_folder_id,
            vault_folder_id=config.source_folder_id,
        )


def test_item_limit_is_enforced_and_reported(tmp_path):
    ids = [f"f_{n}" for n in range(12)]
    config, db, drive = _setup(tmp_path, ids)
    with pytest.raises(ValueError):
        _plan(config, db, drive, max_items=MAX_PLAN_ITEMS + 1)
    plan = _plan(config, db, drive, max_items=MAX_PLAN_ITEMS)
    assert len(plan["items"]) == MAX_PLAN_ITEMS
    assert plan["counts"]["items_truncated_by_limit"] == 2

    plan["items"].append(dict(plan["items"][0], file_id="f_extra"))
    plan["plan_sha256"] = compute_plan_sha256(plan)
    with pytest.raises(RuntimeError, match="limit"):
        execute_move_plan(config, db, drive, plan, plan["plan_sha256"], max_items=MAX_PLAN_ITEMS)


# --- Execution ---------------------------------------------------------------------------------


def test_execute_moves_and_verifies_readback(tmp_path):
    config, db, drive = _setup(tmp_path, ["f_good"])
    plan = _plan(config, db, drive)
    result = execute_move_plan(config, db, drive, plan, plan["plan_sha256"])
    assert result["status"] == "applied"
    assert result["counts"]["moved"] == 1
    assert drive.items["f_good"]["parents"] == [VAULT_HS]
    journal = db.get_rollback_manifest(result["manifest_id"])
    assert journal["items"]["f_good"]["original_parents"] == [config.source_folder_id]


def test_repeat_execution_is_idempotent(tmp_path):
    config, db, drive = _setup(tmp_path, ["f_good"])
    plan = _plan(config, db, drive)
    first = execute_move_plan(config, db, drive, plan, plan["plan_sha256"])
    second = execute_move_plan(config, db, drive, plan, plan["plan_sha256"])
    assert first["manifest_id"] == second["manifest_id"]
    assert len(drive.move_calls) == 1


def test_destination_already_reached_is_a_verified_noop(tmp_path):
    config, db, drive = _setup(tmp_path, ["f_good"])
    plan = _plan(config, db, drive)
    drive.items["f_good"]["parents"] = [VAULT_HS]
    result = execute_move_plan(config, db, drive, plan, plan["plan_sha256"])
    assert result["counts"]["already_correct"] == 1
    assert drive.move_calls == []


def test_timeout_after_server_success_is_reconciled_not_retried(tmp_path):
    config, db, drive = _setup(tmp_path, ["f_good"])
    plan = _plan(config, db, drive)
    drive.behaviour["f_good"] = "raise_after"
    result = execute_move_plan(config, db, drive, plan, plan["plan_sha256"])
    assert result["counts"]["moved"] == 1
    assert result["items"][0]["detail"].startswith("reconciled")
    assert drive.items["f_good"]["parents"] == [VAULT_HS]


def test_readback_failure_then_resume_detects_the_moved_file(tmp_path):
    config, db, drive = _setup(tmp_path, ["f_good"])
    plan = _plan(config, db, drive)
    drive.fail_readback_after_move.add("f_good")  # fails the post-move readback only
    first = execute_move_plan(config, db, drive, plan, plan["plan_sha256"])
    assert first["items"][0]["state"] == "unknown_needs_reconcile"

    second = execute_move_plan(config, db, drive, plan, plan["plan_sha256"])
    assert second["counts"]["already_correct"] == 1
    assert len(drive.move_calls) == 1


def test_source_drift_is_a_conflict_not_a_retry(tmp_path):
    config, db, drive = _setup(tmp_path, ["f_good"])
    plan = _plan(config, db, drive)
    drive.items["f_good"]["parents"] = ["SOMEWHERE_ELSE"]
    result = execute_move_plan(config, db, drive, plan, plan["plan_sha256"])
    assert result["counts"]["conflict"] == 1
    assert drive.move_calls == []


def test_stale_plan_destination_aborts_before_any_mutation(tmp_path):
    config, db, drive = _setup(tmp_path, ["f_good"])
    plan = _plan(config, db, drive)
    drive.folders = {"Techno": ["V_TECH"]}
    with pytest.raises(RuntimeError, match="stale plan"):
        execute_move_plan(config, db, drive, plan, plan["plan_sha256"])
    assert drive.move_calls == []


def test_systemic_permission_error_stops_the_batch(tmp_path):
    config, db, drive = _setup(tmp_path, ["f_a", "f_b"])
    plan = _plan(config, db, drive)
    drive.behaviour["f_a"] = "permission"
    result = execute_move_plan(config, db, drive, plan, plan["plan_sha256"], sleep_fn=lambda _s: None)
    assert result["counts"]["failed"] == 1
    assert result["counts"]["held_systemic_error"] == 1
    assert result["status"] == "failed"


def test_partial_failure_is_reported_honestly(tmp_path):
    config, db, drive = _setup(tmp_path, ["f_a", "f_b"])
    plan = _plan(config, db, drive)
    drive.behaviour["f_b"] = "raise_before"
    result = execute_move_plan(config, db, drive, plan, plan["plan_sha256"], sleep_fn=lambda _s: None)
    assert result["status"] == "partial"
    assert result["counts"]["moved"] == 1
    assert result["counts"]["unknown_needs_reconcile"] == 1


def test_tampered_or_changed_plan_is_refused(tmp_path):
    config, db, drive = _setup(tmp_path, ["f_good"])
    plan = _plan(config, db, drive)
    with pytest.raises(RuntimeError, match="confirm-sha256"):
        execute_move_plan(config, db, drive, plan, "0" * 64)

    changed = dict(plan)
    changed["items"] = [dict(plan["items"][0], destination_parent_id="EVIL_FOLDER")]
    with pytest.raises(RuntimeError, match="confirm-sha256"):
        execute_move_plan(config, db, drive, changed, plan["plan_sha256"])

    promoted = dict(plan, move_authorized=True)
    with pytest.raises(RuntimeError, match="move_authorized"):
        execute_move_plan(config, db, drive, promoted, compute_plan_sha256(promoted))
    assert drive.move_calls == []


def test_plan_from_another_configuration_is_refused(tmp_path):
    from types import SimpleNamespace

    config, db, drive = _setup(tmp_path, ["f_good"])
    plan = _plan(config, db, drive)
    other = SimpleNamespace(source_folder_id="DIFFERENT_SOURCE", vault_folder_id=config.vault_folder_id)
    with pytest.raises(RuntimeError, match="does not match configuration"):
        execute_move_plan(other, db, drive, plan, plan["plan_sha256"])


# --- Rollback ----------------------------------------------------------------------------------


def _rollback_plan(fid, current, original):
    plan = {
        "plan_version": 1,
        "mode": "drive_move_rollback",
        "items": [{"file_id": fid, "current_parent_id": current, "original_parent_id": original}],
    }
    plan["plan_sha256"] = compute_rollback_sha256(plan)
    return plan


def test_rollback_restores_the_original_parent(tmp_path):
    config, db, drive = _setup(tmp_path, ["f_good"])
    plan = _plan(config, db, drive)
    execute_move_plan(config, db, drive, plan, plan["plan_sha256"])
    rb = _rollback_plan("f_good", VAULT_HS, config.source_folder_id)
    result = rollback_move_plan(config, db, drive, rb, rb["plan_sha256"])
    assert result["counts"]["restored"] == 1
    assert drive.items["f_good"]["parents"] == [config.source_folder_id]


def test_rollback_skips_when_current_state_changed(tmp_path):
    config, db, drive = _setup(tmp_path, ["f_good"])
    plan = _plan(config, db, drive)
    execute_move_plan(config, db, drive, plan, plan["plan_sha256"])
    drive.items["f_good"]["parents"] = ["USER_MOVED_IT"]
    rb = _rollback_plan("f_good", VAULT_HS, config.source_folder_id)
    result = rollback_move_plan(config, db, drive, rb, rb["plan_sha256"])
    assert result["counts"]["skipped_current_state_changed"] == 1
    assert drive.items["f_good"]["parents"] == ["USER_MOVED_IT"]


def test_rollback_refuses_a_tampered_digest(tmp_path):
    config, db, drive = _setup(tmp_path, ["f_good"])
    rb = _rollback_plan("f_good", VAULT_HS, config.source_folder_id)
    rb["items"][0]["original_parent_id"] = "ELSEWHERE"
    with pytest.raises(RuntimeError, match="confirm-sha256"):
        rollback_move_plan(config, db, drive, rb, compute_rollback_sha256(rb))


# --- Drive client scope ------------------------------------------------------------------------

class _FakeRequest:
    def __init__(self, payload):
        self.payload = payload

    def execute(self, num_retries=0):
        return self.payload


class _FakeFiles:
    def __init__(self, pages, get_payload=None):
        self.pages = list(pages)
        self.get_payload = get_payload or {"id": "SRC"}
        self.list_calls = []

    def get(self, **kwargs):
        return _FakeRequest(self.get_payload)

    def list(self, **kwargs):
        self.list_calls.append(kwargs)
        return _FakeRequest(self.pages.pop(0))


class _FakeService:
    def __init__(self, files):
        self._files = files

    def files(self):
        return self._files


def _drive_with(root_item, pages):
    svc = object.__new__(DriveService)
    svc.credentials = None
    svc._auth_session = None
    svc._move_service = None
    svc.service = _FakeService(_FakeFiles(pages))
    return svc


def test_list_audio_children_skips_shortcuts_folders_and_non_audio():
    drive = _drive_with(
        {"id": "SRC"},
        [
            {
                "files": [
                    {"id": "a", "name": "Track.flac", "mimeType": "audio/flac", "parents": ["SRC"]},
                    {"id": "b", "name": "Cover.jpg", "mimeType": "image/jpeg", "parents": ["SRC"]},
                    {"id": "c", "name": "Sub", "mimeType": "application/vnd.google-apps.folder", "parents": ["SRC"]},
                    {"id": "d", "name": "Link", "mimeType": "application/vnd.google-apps.shortcut", "parents": ["SRC"]},
                ]
            }
        ],
    )
    children = drive.list_audio_children("SRC")
    assert [c["id"] for c in children] == ["a"]


def test_move_file_is_disabled_unless_explicitly_enabled():
    drive = _drive_with({"id": "SRC"}, [])
    with pytest.raises(RuntimeError, match="disabled"):
        drive.move_file("a", "DEST", "SRC")


def test_rollback_plan_can_be_built_from_the_move_journal(tmp_path):
    from musicvault.core.drive_moves import build_rollback_plan

    config, db, drive = _setup(tmp_path, ["f_good"])
    plan = _plan(config, db, drive)
    result = execute_move_plan(config, db, drive, plan, plan["plan_sha256"])
    rb = build_rollback_plan(db, result["manifest_id"])
    assert rb["mode"] == "drive_move_rollback"
    assert rb["items"] == [
        {"file_id": "f_good", "current_parent_id": VAULT_HS, "original_parent_id": config.source_folder_id}
    ]
    rb["plan_sha256"] = compute_rollback_sha256(rb)
    done = rollback_move_plan(config, db, drive, rb, rb["plan_sha256"])
    assert done["counts"]["restored"] == 1


def test_rollback_plan_refuses_multi_parent_originals(tmp_path):
    from musicvault.core.drive_moves import build_rollback_plan

    config, db, drive = _setup(tmp_path, ["f_good"])
    plan = _plan(config, db, drive)
    result = execute_move_plan(config, db, drive, plan, plan["plan_sha256"])
    journal = db.get_rollback_manifest(result["manifest_id"])
    journal["items"]["f_good"]["original_parents"] = [config.source_folder_id, "ANOTHER_PARENT"]
    db.save_rollback_manifest(result["manifest_id"], journal["status"], journal)
    rb = build_rollback_plan(db, result["manifest_id"])
    assert rb["items"] == []
    assert rb["skipped"][0]["reason"] == "original_parents_not_unique"
