"""v2.2.3 requirement 12 — manual subgenre Sheet workflow.

The operator selects a ``User Subgenre`` in the Tracks sheet (an editable, non-strict dropdown), the
existing sync turns it into a durable lock, and this workflow previews then executes the
corresponding Vault sub-folder placement. These tests pin the whole loop against local Drive and
Sheet fakes:

* only the user's selection drives movement; a machine suggestion alone creates no work;
* the parent genre is never changed and an incompatible pair is held;
* a missing subgenre folder is proposed, approved, created with read-back, and only then used;
* already-correct nested placements are no-ops;
* a tampered digest, a partial per-ID approval or a partial folder approval moves nothing;
* an interrupted run resumes without duplicate moves, and an unknown transport outcome is never
  retried;
* rollback restores the journaled original parents;
* concurrent execution is refused through the shared database lock.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from musicvault.config import Config
from musicvault.core.inventory import scan_root
from musicvault.core.manual_state import build_manual_snapshot
from musicvault.core.subgenre_workflow import (
    SUBGENRE_JOURNAL_KIND,
    SUBGENRE_PLAN_MODE,
    SUBGENRE_ROLLBACK_JOURNAL_KIND,
    build_editable_subgenre_dropdown,
    build_subgenre_move_plan,
    build_subgenre_rollback_plan,
    compute_subgenre_plan_sha256,
    execute_subgenre_move_plan,
    execute_subgenre_rollback_plan,
    summarize_subgenre_plan,
)
from musicvault.db import Database
from musicvault.db_lock import database_lock
from musicvault.models import Candidate, TrackMetadata

FOLDER = "application/vnd.google-apps.folder"
AUDIO = "audio/flac"

HS = "VAULT_HS"
HC = "VAULT_HC"
HS_SUB = "VAULT_HS_SUB"
SOURCE_NESTED = "SRC_NESTED"


class FolderDrive:
    """In-memory Drive with real folder ancestry, moves and approved folder creation."""

    def __init__(self, config, nodes):
        self.source = config.source_folder_id
        self.vault = config.vault_folder_id
        self.nodes = {
            str(n["id"]): {
                "id": str(n["id"]),
                "name": str(n["name"]),
                "parents": [str(p) for p in (n.get("parents") or [])],
                "mimeType": str(n.get("mimeType") or AUDIO),
                "trashed": bool(n.get("trashed")),
            }
            for n in nodes
        }
        self.moves = []
        self.applied = []
        self.created = []
        self.create_attempts = 0
        self.forbidden_calls = []
        self.fail_create = set()
        self.fail_move_before = set()
        self.fail_move_after = set()
        self.interrupt_on = set()
        self.move_attempts = 0

    def _ancestors(self, file_id):
        seen, node, out = set(), str(file_id), []
        while True:
            entry = self.nodes.get(node)
            if not entry or not entry["parents"]:
                break
            node = entry["parents"][0]
            if node in seen:
                break
            seen.add(node)
            out.append(node)
        return out

    def scan_inventory(self, root):
        for node in self.nodes.values():
            if node["mimeType"] == FOLDER:
                continue
            if str(root) in self._ancestors(node["id"]):
                yield {
                    "id": node["id"],
                    "name": node["name"],
                    "parents": list(node["parents"]),
                    "scanned_parent": str(root),
                    "scanned_path": [node["name"]],
                    "mimeType": node["mimeType"],
                    "md5Checksum": "v1",
                }

    def list_audio_children(self, parent_id):
        return [
            {
                "id": node["id"],
                "name": node["name"],
                "mimeType": node["mimeType"],
                "parents": list(node["parents"]),
            }
            for node in self.nodes.values()
            if node["mimeType"] != FOLDER and str(parent_id) in node["parents"]
        ]

    def get_children_folders(self, root):
        found = {}
        for node in self.nodes.values():
            if node["mimeType"] == FOLDER and str(root) in node["parents"]:
                found.setdefault(node["name"], []).append(node["id"])
        return found

    def inspect_file(self, file_id):
        node = self.nodes.get(str(file_id))
        if node is None:
            raise KeyError(f"no such file {file_id}")
        return {
            "id": node["id"],
            "name": node["name"],
            "parents": list(node["parents"]),
            "mimeType": node["mimeType"],
            "trashed": node["trashed"],
        }

    def create_folder_once(self, parent_id, folder_name, allow_live_writes=False):
        if not allow_live_writes:
            raise RuntimeError("live folder creation disabled")
        self.create_attempts += 1
        if folder_name in self.fail_create:
            raise TimeoutError("simulated folder-create transport failure")
        fid = f"NEW_{len(self.nodes)}"
        self.nodes[fid] = {
            "id": fid,
            "name": str(folder_name),
            "parents": [str(parent_id)],
            "mimeType": FOLDER,
            "trashed": False,
        }
        self.created.append((str(parent_id), str(folder_name), fid))
        return fid

    def move_file(self, file_id, new_parent_id, old_parent_id, allow_live_writes=False):
        if not allow_live_writes:
            raise RuntimeError("live moves disabled")
        fid = str(file_id)
        self.moves.append((fid, str(new_parent_id), str(old_parent_id)))
        self.move_attempts += 1
        if fid in self.interrupt_on:
            raise KeyboardInterrupt("simulated operator interruption")
        if fid in self.fail_move_before:
            raise TimeoutError("simulated transport failure before apply")
        node = self.nodes[fid]
        if str(old_parent_id) not in node["parents"]:
            raise RuntimeError("origin parent mismatch")
        node["parents"] = [str(new_parent_id)]
        self.applied.append((fid, str(new_parent_id), str(old_parent_id)))
        if fid in self.fail_move_after:
            raise TimeoutError("server applied the change but the response was lost")
        return {"id": fid, "name": node["name"], "parents": list(node["parents"])}

    def delete_file(self, file_id, **kwargs):
        self.forbidden_calls.append(("delete", file_id))
        raise RuntimeError("deletion is disabled")


class FakeSheet:
    """Minimal read-only Tracks surface used by ``manual_state``."""

    def __init__(self, rows):
        base = [""] * 27
        base[0], base[1], base[14] = "Title", "Artist", "Drive ID"
        self.headers = base + ["User Genre", "User Subgenre"]
        self.rows = [list(r) for r in rows]

    def fetch_header_row(self, spreadsheet_id, range_name="Tracks!1:1"):
        return list(self.headers)

    def fetch_master_rows(self, spreadsheet_id, range_name="Tracks!A2:AA"):
        return [list(r) for r in self.rows]


def _candidate(genre="Hardstyle"):
    return Candidate(
        provider="SonoVault",
        title="Track",
        artists=["Artist"],
        duration=180.0,
        genre=[genre],
        verification="Duration supported",
        source_family="sonovault",
        match_confidence="exact",
        genre_evidence_kind="recording_specific",
        content_version="v1",
    )


def _nodes(specs):
    return [
        {"id": fid, "name": name, "parents": list(parents), "mimeType": FOLDER if kind == "folder" else AUDIO}
        for fid, (name, parents, kind) in specs.items()
    ]


def _setup(tmp_path, files, *, folders=None, evidence=None, genre_decisions=None):
    config = Config(tmp_path)
    db = Database(config.db_path)
    specs = {
        config.source_folder_id: ("Source", [], "folder"),
        config.vault_folder_id: ("Vault", [], "folder"),
        SOURCE_NESTED: ("Nested Source", [config.source_folder_id], "folder"),
        HS: ("Hardstyle", [config.vault_folder_id], "folder"),
        HC: ("Hardcore", [config.vault_folder_id], "folder"),
        HS_SUB: ("Rawstyle", [HS], "folder"),
    }

    tokens = {
        "SOURCE": config.source_folder_id,
        "VAULT": config.vault_folder_id,
        "HS": HS,
        "HC": HC,
        "HS_SUB": HS_SUB,
        "NESTED": SOURCE_NESTED,
    }

    def _resolve(parents):
        return [tokens.get(p, p) for p in parents]

    for fid, (name, parents) in (folders or {}).items():
        specs[fid] = (name, _resolve(parents), "folder")
    for fid, (name, parents) in files.items():
        specs[fid] = (name, _resolve(parents), "audio")
    drive = FolderDrive(config, _nodes(specs))
    scan_root(db, drive, config.source_folder_id, "source")
    scan_root(db, drive, config.vault_folder_id, "destination")
    for n, (fid, (name, _parents)) in enumerate(sorted(files.items())):
        db.update_hydration_result(
            fid,
            "success",
            "v1",
            method="filename_hint",
            metadata=TrackMetadata(version="v1", artist="Artist", title=f"Title {n}", duration=180.0),
        )
        genre = (evidence or {}).get(fid, "Hardstyle")
        db.update_research_result(
            fid,
            status="success",
            version="v1",
            candidates=[_candidate(genre)] if genre else [],
            provider_calls={"_meta": {"lookup_complete": True}},
            research_incomplete=False,
        )
        _decide(db, fid, "genre", (genre_decisions or {}).get(fid, genre or ""), state="RESOLVED")
    return config, db, drive


def _decide(db, file_id, field, value, *, state="USER_LOCKED", level="USER", reason="test"):
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES (?, ?, ?, ?, ?, ?, '2026-12-08T00:00:00Z') "
            "ON CONFLICT(file_id, field_name) DO UPDATE SET value=excluded.value, "
            "level=excluded.level, state=excluded.state, reason=excluded.reason, "
            "updated_utc=excluded.updated_utc",
            (str(file_id), str(field), str(value), level, state, reason),
        )


def _snapshot(config, db, selections):
    """``selections`` maps file_id -> (user_genre, user_subgenre) with a durable matching lock."""
    rows = []
    for n, (fid, (user_genre, user_sub)) in enumerate(sorted(selections.items())):
        row = [""] * 29
        row[0], row[1], row[14] = f"Title {n}", "Artist", fid
        row[27], row[28] = user_genre, user_sub
        rows.append(row)
        if user_sub:
            _decide(db, fid, "subgenre", user_sub, reason="user_confirmed_sheet_subgenre")
        if user_genre:
            _decide(db, fid, "genre", user_genre, reason="user_confirmed_sheet_genre")
    return build_manual_snapshot(
        db, sheets=FakeSheet(rows), spreadsheet_id=config.sheet_id, file_ids=list(selections)
    )


def _plan(config, db, drive, snapshot, **kwargs):
    return build_subgenre_move_plan(config, db, drive, manual_snapshot=snapshot, **kwargs)


def _execute(config, db, drive, plan, snapshot, tmp_path, **kwargs):
    kwargs.setdefault("approve_file_ids", [i["file_id"] for i in plan["items"]])
    kwargs.setdefault("journal_path", tmp_path / "subgenre_journal.jsonl")
    kwargs.setdefault("use_database_lock", False)
    return execute_subgenre_move_plan(
        config, db, drive, plan, plan["plan_sha256"], manual_snapshot=snapshot, **kwargs
    )


@pytest.fixture
def allow_folder_writes(monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("VAULT_FOLDER_APPLY_ENABLED", "true")


# --- Plan semantics ----------------------------------------------------------------------------


def test_plan_is_read_only_digest_bound_and_moves_nothing(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["HS"])})
    snapshot = _snapshot(config, db, {"f1": ("", "Rawstyle")})

    plan = _plan(config, db, drive, snapshot)

    assert plan["mode"] == SUBGENRE_PLAN_MODE
    assert plan["move_authorized"] is False and plan["executable"] is False
    assert plan["plan_sha256"] == compute_subgenre_plan_sha256(plan)
    assert [i["file_id"] for i in plan["items"]] == ["f1"]
    item = plan["items"][0]
    assert item["action"] == "move"
    assert item["destination_parent_id"] == HS_SUB
    assert item["destination_path"] == "Hardstyle/Rawstyle"
    assert item["genre"] == "Hardstyle"
    assert drive.moves == [] and drive.created == []
    assert plan["safety"]["preview_only"] is True
    assert plan["safety"]["changes_parent_genre"] is False


def test_machine_suggestion_alone_creates_no_work(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["HS"])})
    # A machine decision exists, but the operator selected no subgenre in the sheet.
    _decide(db, "f1", "subgenre", "Rawstyle", state="RESOLVED", level="MEDIUM")
    row = [""] * 29
    row[0], row[1], row[14] = "Title", "Artist", "f1"
    snapshot = build_manual_snapshot(
        db, sheets=FakeSheet([row]), spreadsheet_id=config.sheet_id, file_ids=["f1"]
    )

    plan = _plan(config, db, drive, snapshot)

    assert plan["items"] == []
    assert plan["counts"]["skipped_no_user_selection"] == 1
    assert plan["holds"] == []
    assert drive.moves == [] and drive.created == []


def test_incompatible_parent_and_subgenre_pair_is_held(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["HC"])}, genre_decisions={"f1": "Hardcore"})
    snapshot = _snapshot(config, db, {"f1": ("", "Rawstyle")})

    plan = _plan(config, db, drive, snapshot)

    assert plan["items"] == []
    assert plan["counts"]["holds_by_reason"] == {"genre_subgenre_incompatible": 1}
    assert "Hardstyle" in plan["holds"][0]["detail"]
    assert drive.moves == []


def test_already_correct_nested_placement_is_a_noop(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["HS_SUB"])})
    snapshot = _snapshot(config, db, {"f1": ("", "Rawstyle")})

    plan = _plan(config, db, drive, snapshot)

    assert plan["items"] == []
    assert plan["counts"]["already_correct"] == 1
    assert plan["already_correct"][0]["destination_parent_id"] == HS_SUB
    assert drive.moves == []


def test_source_file_is_not_reorganised_by_a_subgenre_selection(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["SOURCE"])})
    snapshot = _snapshot(config, db, {"f1": ("", "Rawstyle")})

    requested = _plan(config, db, drive, snapshot, file_ids=["f1"])
    assert requested["counts"]["holds_by_reason"] == {"not_in_vault": 1}
    assert requested["items"] == []

    whole = _plan(config, db, drive, snapshot)
    assert whole["counts"]["skipped_outside_vault"] == 1
    assert whole["holds"] == []
    assert drive.moves == []


def test_missing_subgenre_folder_is_proposed_but_not_created_by_the_plan(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["HS"])})
    snapshot = _snapshot(config, db, {"f1": ("", "Euphoric")})

    plan = _plan(config, db, drive, snapshot)

    assert len(plan["proposed_folders"]) == 1
    proposed = plan["proposed_folders"][0]
    assert proposed["folder_name"] == "Euphoric"
    assert proposed["path"] == "Hardstyle/Euphoric"
    assert plan["items"][0]["action"] == "create_folder_then_move"
    assert plan["items"][0]["destination_parent_id"] == ""
    assert drive.created == []
    assert drive.moves == []


def test_plan_holds_an_unknown_subgenre_from_a_supplied_snapshot(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["HS"])})
    # A legacy/imported snapshot can carry a value the taxonomy does not know; the planner must
    # hold it explicitly instead of inventing a folder. (A fresh Sheet read is rejected earlier by
    # manual_state with its own `manual_subgenre_invalid` hold.)
    snapshot = {
        "mode": "sheet+locks",
        "digest": "legacy",
        "sheet_checked": True,
        "files": {
            "f1": {
                "file_id": "f1",
                "sheet_row": 2,
                "user_genre": "",
                "user_subgenre": "NotARealSubgenre",
                "locked_genre": "",
                "locked_subgenre": "",
                "locked_fields": [],
                "status": "ok",
                "reason": "",
                "detail": "",
                "sheet_checked": True,
                "snapshot": "legacy-snapshot",
            }
        },
    }

    plan = _plan(config, db, drive, snapshot)

    assert plan["items"] == []
    assert plan["counts"]["holds_by_reason"] == {"unknown_subgenre": 1}
    assert drive.moves == []


# --- Execution gates ---------------------------------------------------------------------------


def test_tampered_digest_and_partial_approvals_move_nothing(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["HS"]), "f2": ("C - D.flac", ["HS"])})
    snapshot = _snapshot(config, db, {"f1": ("", "Rawstyle"), "f2": ("", "Rawstyle")})
    plan = _plan(config, db, drive, snapshot)
    assert len(plan["items"]) == 2

    tampered = json.loads(json.dumps(plan))
    tampered["items"][0]["destination_parent_id"] = HC
    with pytest.raises(RuntimeError, match="confirm-sha256"):
        _execute(config, db, drive, tampered, snapshot, tmp_path)

    with pytest.raises(RuntimeError, match="approvals"):
        _execute(config, db, drive, plan, snapshot, tmp_path, approve_file_ids=["f1"])

    with pytest.raises(RuntimeError, match="approved folder keys"):
        _execute(
            config,
            db,
            drive,
            plan,
            snapshot,
            tmp_path,
            approve_folder_keys=["bogus::key"],
        )

    assert drive.moves == []


def test_execution_requires_live_sheet_authority(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["HS"])})
    snapshot = _snapshot(config, db, {"f1": ("", "Rawstyle")})
    plan = _plan(config, db, drive, snapshot)

    with pytest.raises(RuntimeError, match="Tracks sheet must be re-read"):
        execute_subgenre_move_plan(
            config,
            db,
            drive,
            plan,
            plan["plan_sha256"],
            approve_file_ids=["f1"],
            journal_path=tmp_path / "j.jsonl",
            use_database_lock=False,
        )
    assert drive.moves == []


def test_a_changed_sheet_selection_is_a_stale_plan(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["HS"])})
    snapshot = _snapshot(config, db, {"f1": ("", "Rawstyle")})
    plan = _plan(config, db, drive, snapshot)
    # The operator changes the cell after approving the plan.
    changed = _snapshot(config, db, {"f1": ("", "Euphoric")})

    result = _execute(config, db, drive, plan, changed, tmp_path)

    assert result["status"] == "failed"
    assert result["items"][0]["state"] == "stale_plan"
    assert drive.moves == []


# --- Execution ---------------------------------------------------------------------------------


def test_execution_moves_the_file_and_keeps_the_parent_genre(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["HS"])})
    snapshot = _snapshot(config, db, {"f1": ("", "Rawstyle")})
    plan = _plan(config, db, drive, snapshot)

    result = _execute(config, db, drive, plan, snapshot, tmp_path)

    assert result["status"] == "applied"
    assert result["counts"]["moved"] == 1
    assert drive.moves == [("f1", HS_SUB, HS)]
    track = db.get_track("f1")
    assert track.parent_id == HS_SUB
    assert track.is_live_source is False
    # The parent genre decision is untouched: a subgenre sync never changes the parent.
    with db._get_connection() as conn:
        genre = conn.execute(
            "SELECT value, state FROM field_decisions WHERE file_id='f1' AND field_name='genre'"
        ).fetchone()
    assert (genre["value"], genre["state"]) == ("Hardstyle", "RESOLVED")
    journal = json.loads((tmp_path / "subgenre_journal.jsonl").read_text(encoding="utf-8"))
    assert journal["kind"] == SUBGENRE_JOURNAL_KIND
    assert journal["items"]["f1"]["state"] == "moved"
    assert journal["items"]["f1"]["local_membership"] == "updated"


def test_approved_missing_folder_is_created_verified_and_then_used(tmp_path, allow_folder_writes):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["HS"])})
    snapshot = _snapshot(config, db, {"f1": ("", "Euphoric")})
    plan = _plan(config, db, drive, snapshot)
    folder_key_value = plan["proposed_folders"][0]["folder_key"]

    result = _execute(
        config,
        db,
        drive,
        plan,
        snapshot,
        tmp_path,
        approve_folder_keys=[folder_key_value],
    )

    assert result["status"] == "applied"
    assert drive.created and drive.created[0][:2] == (HS, "Euphoric")
    created_id = drive.created[0][2]
    assert drive.moves == [("f1", created_id, HS)]
    assert result["folders"][folder_key_value]["folder_id"] == created_id
    assert db.get_track("f1").parent_id == created_id

    # A second execution of the same approved plan is a duplicate, not another create/move.
    again = _execute(
        config, db, drive, plan, snapshot, tmp_path, approve_folder_keys=[folder_key_value]
    )
    assert again["status"] == "duplicate_execution"
    assert drive.create_attempts == 1
    assert drive.moves == [("f1", created_id, HS)]


def test_folder_creation_refusal_blocks_all_moves(tmp_path, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")  # gate deliberately not fully open
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["HS"])})
    snapshot = _snapshot(config, db, {"f1": ("", "Euphoric")})
    plan = _plan(config, db, drive, snapshot)

    result = _execute(config, db, drive, plan, snapshot, tmp_path)

    assert result["status"] == "refused"
    assert drive.moves == [] and drive.create_attempts == 0


def test_unknown_folder_creation_is_not_retried_on_resume(tmp_path, allow_folder_writes):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["HS"])})
    snapshot = _snapshot(config, db, {"f1": ("", "Euphoric")})
    plan = _plan(config, db, drive, snapshot)
    drive.fail_create.add("Euphoric")

    first = _execute(config, db, drive, plan, snapshot, tmp_path)
    assert first["status"] == "failed"
    assert first["counts"]["moved"] == 0
    assert first["counts"]["held_recheck"] == 1
    assert drive.create_attempts == 1
    assert drive.moves == []

    second = _execute(config, db, drive, plan, snapshot, tmp_path)
    assert second["counts"]["moved"] == 0
    assert drive.create_attempts == 1, "an unknown folder outcome must never be retried blindly"
    assert drive.moves == []


def test_interrupted_execution_resumes_without_duplicate_moves(tmp_path):
    config, db, drive = _setup(
        tmp_path, {"f1": ("A - B.flac", ["HS"]), "f2": ("C - D.flac", ["HS"])}
    )
    snapshot = _snapshot(config, db, {"f1": ("", "Rawstyle"), "f2": ("", "Rawstyle")})
    plan = _plan(config, db, drive, snapshot)
    drive.interrupt_on.add("f2")

    with pytest.raises(KeyboardInterrupt):
        _execute(config, db, drive, plan, snapshot, tmp_path, batch_size=2)

    assert drive.moves == [("f1", HS_SUB, HS), ("f2", HS_SUB, HS)]
    drive.interrupt_on.clear()

    result = _execute(config, db, drive, plan, snapshot, tmp_path, batch_size=2)

    assert result["status"] == "applied"
    assert result["counts"]["moved"] == 2
    assert sorted(drive.applied) == [("f1", HS_SUB, HS), ("f2", HS_SUB, HS)]
    assert drive.move_attempts == 3  # f2's interrupted attempt plus one resume attempt


def test_unknown_transport_outcome_is_reconciled_and_never_replayed(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["HS"])})
    snapshot = _snapshot(config, db, {"f1": ("", "Rawstyle")})
    plan = _plan(config, db, drive, snapshot)
    drive.fail_move_after.add("f1")  # the server applies the move, then the response is lost

    first = _execute(config, db, drive, plan, snapshot, tmp_path)
    assert first["counts"]["moved"] == 1, "read-back reconciliation must recognise the applied move"
    assert drive.moves == [("f1", HS_SUB, HS)]

    second = _execute(config, db, drive, plan, snapshot, tmp_path)
    assert second["status"] == "duplicate_execution"
    assert drive.moves == [("f1", HS_SUB, HS)]
    assert drive.move_attempts == 1


def test_unapplied_unknown_outcome_blocks_a_replay(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["HS"])})
    snapshot = _snapshot(config, db, {"f1": ("", "Rawstyle")})
    plan = _plan(config, db, drive, snapshot)
    drive.fail_move_before.add("f1")

    before = db.get_track("f1").parent_id
    first = _execute(config, db, drive, plan, snapshot, tmp_path)
    assert first["counts"]["unknown_needs_reconcile"] == 1
    assert db.get_track("f1").parent_id == before

    drive.fail_move_before.clear()
    second = _execute(config, db, drive, plan, snapshot, tmp_path)
    assert second["status"] == "duplicate_execution"
    assert drive.move_attempts == 1
    assert db.get_track("f1").parent_id == before


def test_concurrent_execution_is_refused_by_the_database_lock(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["HS"])})
    snapshot = _snapshot(config, db, {"f1": ("", "Rawstyle")})
    plan = _plan(config, db, drive, snapshot)

    with database_lock(Path(config.db_path)):
        with pytest.raises(RuntimeError, match="database lock"):
            _execute(config, db, drive, plan, snapshot, tmp_path, use_database_lock=True)

    assert drive.moves == []


# --- Rollback ----------------------------------------------------------------------------------


def test_rollback_restores_the_journaled_original_parent(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["HS"])})
    snapshot = _snapshot(config, db, {"f1": ("", "Rawstyle")})
    plan = _plan(config, db, drive, snapshot)
    applied = _execute(config, db, drive, plan, snapshot, tmp_path)
    assert db.get_track("f1").parent_id == HS_SUB

    rollback = build_subgenre_rollback_plan(db, applied["manifest_id"])
    assert rollback["items"] == [
        {"file_id": "f1", "name": "A - B.flac", "current_parent_id": HS_SUB, "original_parent_id": HS}
    ]

    result = execute_subgenre_rollback_plan(
        config,
        db,
        drive,
        rollback,
        rollback["plan_sha256"],
        journal_path=tmp_path / "rollback.jsonl",
        use_database_lock=False,
    )

    assert result["status"] == "applied"
    assert result["counts"]["moved"] == 1
    assert drive.moves[-1] == ("f1", HS, HS_SUB)
    assert db.get_track("f1").parent_id == HS
    journal = json.loads((tmp_path / "rollback.jsonl").read_text(encoding="utf-8"))
    assert journal["kind"] == SUBGENRE_ROLLBACK_JOURNAL_KIND


def test_rollback_plan_refuses_a_tampered_digest(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["HS"])})
    snapshot = _snapshot(config, db, {"f1": ("", "Rawstyle")})
    plan = _plan(config, db, drive, snapshot)
    applied = _execute(config, db, drive, plan, snapshot, tmp_path)
    rollback = build_subgenre_rollback_plan(db, applied["manifest_id"])
    tampered = json.loads(json.dumps(rollback))
    tampered["items"][0]["original_parent_id"] = HC

    with pytest.raises(RuntimeError, match="confirm-sha256"):
        execute_subgenre_rollback_plan(
            config,
            db,
            drive,
            tampered,
            rollback["plan_sha256"],
            journal_path=tmp_path / "rollback.jsonl",
            use_database_lock=False,
        )
    assert db.get_track("f1").parent_id == HS_SUB


# --- Sheet dropdown and reporting ---------------------------------------------------------------


def test_editable_dropdown_is_non_strict_deduplicated_and_validated():
    dropdown = build_editable_subgenre_dropdown(
        ["rawstyle", "Rawstyle", "Euphoric", "Not/A/Folder"],
        existing=["Frenchtempo / Hybrid"],
    )

    rule = dropdown["requests"][0]["setDataValidation"]["rule"]
    assert rule["strict"] is False
    assert rule["showCustomUi"] is True
    values = [v["userEnteredValue"] for v in rule["condition"]["values"]]
    assert values.count("Rawstyle") == 1
    assert "Euphoric" in values
    assert dropdown["editable"] is True
    # A canonical taxonomy label may contain " / " (the folder layer sanitises it); an unknown value
    # with a path separator is refused rather than turned into a nested path.
    assert "Frenchtempo / Hybrid" in values
    assert [r["value"] for r in dropdown["rejected_values"]] == ["Not/A/Folder"]


def test_summary_reports_counts_holds_and_folders(tmp_path):
    config, db, drive = _setup(
        tmp_path,
        {"f1": ("A - B.flac", ["HS"]), "f2": ("C - D.flac", ["HS"]), "f3": ("E - F.flac", ["HS"])},
    )
    snapshot = _snapshot(
        config,
        db,
        {"f1": ("", "Rawstyle"), "f2": ("", "Euphoric"), "f3": ("", "BogusValue")},
    )
    plan = _plan(config, db, drive, snapshot)

    summary = summarize_subgenre_plan(plan)

    assert summary["counts"]["moves"] == 1
    assert summary["counts"]["create_folder_then_move"] == 1
    assert summary["counts"]["holds_by_reason"] == {"manual_subgenre_invalid": 1}
    assert [f["path"] for f in summary["proposed_folders"]] == ["Hardstyle/Euphoric"]
    assert {i["file_id"] for i in summary["items"]} == {"f1", "f2"}
