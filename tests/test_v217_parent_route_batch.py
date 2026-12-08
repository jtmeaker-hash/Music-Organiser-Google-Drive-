"""v2.1.7 bounded bulk parent routing across source and existing Vault files.

The v2.1.6 pilot accepted only exact IDs whose live parents included the *source* root, capped at
two items. These tests pin the distinct batch workflow: nested source files, verified wrong Vault
parents, correct sub-folders that must never be flattened, the 10/25 caps, and the one-attempt,
digest-bound, journal-first executor with its reconciliation and repair states.

Every Drive and database interaction is a local fake: no Google client, no network, no live move.
"""
from pathlib import Path

import pytest

from musicvault.config import Config
from musicvault.core.drive_moves import MAX_PARENT_ROUTE_ITEMS
from musicvault.core.inventory import scan_root
from musicvault.core.manual_state import build_manual_snapshot
from musicvault.core.parent_route_batch import (
    BATCH_DEFAULT_ITEMS,
    BATCH_HARD_CAP_ITEMS,
    BATCH_JOURNAL_KIND,
    PARENT_ROUTE_BATCH_MODE,
    PARENT_ROUTE_BATCH_ROLLBACK_MODE,
    ROUTE_SOURCE_TO_VAULT,
    ROUTE_VAULT_CORRECTION,
    build_batch_rollback_plan,
    build_parent_route_batch_plan,
    compute_parent_batch_sha256,
    execute_batch_rollback_plan,
    execute_parent_route_batch_plan,
)
from musicvault.db import Database
from musicvault.models import Candidate, TrackMetadata

FOLDER = "application/vnd.google-apps.folder"
AUDIO = "audio/flac"

NESTED = "SRC_NESTED"
HS = "VAULT_HS"
HC = "VAULT_HC"
HS_SUB = "VAULT_HS_SUB"


class FakeDrive:
    """In-memory Drive surface used by the batch workflow, including folder ancestry."""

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
        self.mutations = []
        self.forbidden_calls = []
        self.fail_inspect = set()
        self.fail_move_before = set()
        self.fail_move_after = set()
        self.tamper_after = {}
        self.tamper_name = {}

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
        if str(file_id) in self.fail_inspect:
            raise TimeoutError("simulated inspect failure")
        node = self.nodes.get(str(file_id))
        if node is None:
            raise KeyError(f"no such file {file_id}")
        out = {
            "id": node["id"],
            "name": self.tamper_name.get(str(file_id), node["name"]),
            "parents": list(node["parents"]),
            "mimeType": node["mimeType"],
            "trashed": node["trashed"],
        }
        if str(file_id) in self.tamper_after:
            out["parents"] = list(self.tamper_after[str(file_id)])
        return out

    def move_file(self, file_id, new_parent_id, old_parent_id, allow_live_writes=False):
        if not allow_live_writes:
            raise RuntimeError("live moves disabled")
        fid = str(file_id)
        self.moves.append((fid, str(new_parent_id), str(old_parent_id)))
        self.mutations.append(("move", fid, str(new_parent_id), str(old_parent_id)))
        if fid in self.fail_move_before:
            raise TimeoutError("simulated transport failure before apply")
        node = self.nodes[fid]
        if str(old_parent_id) not in node["parents"]:
            raise RuntimeError("origin parent mismatch")
        node["parents"] = [str(new_parent_id)]
        if fid in self.fail_move_after:
            raise TimeoutError("server applied the change but the response was lost")
        return {"id": fid, "name": node["name"], "parents": list(node["parents"])}

    def ensure_folder(self, parent_id, folder_name, allow_live_writes=False):
        self.forbidden_calls.append(("ensure_folder", parent_id, folder_name))
        raise RuntimeError("folder creation is disabled")

    def delete_file(self, file_id, **kwargs):
        self.forbidden_calls.append(("delete", file_id))
        raise RuntimeError("deletion is disabled")


def _sonovault(genre="Hardstyle"):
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
    """``specs`` maps id -> (name, parents, kind) for both files and folders."""
    out = []
    for fid, (name, parents, kind) in specs.items():
        out.append(
            {
                "id": fid,
                "name": name,
                "parents": list(parents),
                "mimeType": FOLDER if kind == "folder" else AUDIO,
            }
        )
    return out


def _setup(tmp_path, files, *, folders=None, evidence=None, config_hook=None):
    """Build config + DB rows + fake Drive for the exact file layout under test."""
    config = Config(tmp_path)
    if config_hook is not None:
        config_hook(config)
    db = Database(config.db_path)
    specs = {
        config.source_folder_id: ("Source", [], "folder"),
        config.vault_folder_id: ("Vault", [], "folder"),
        NESTED: ("Nested Source", [config.source_folder_id], "folder"),
        HS: ("Hardstyle", [config.vault_folder_id], "folder"),
        HC: ("Hardcore", [config.vault_folder_id], "folder"),
        HS_SUB: ("Rawstyle", [HS], "folder"),
    }
    def _resolve(parents):
        resolved = []
        for parent in parents:
            if parent == "SOURCE":
                resolved.append(config.source_folder_id)
            elif parent == "VAULT":
                resolved.append(config.vault_folder_id)
            else:
                resolved.append(parent)
        return resolved

    folders = folders or {}
    specs.update(
        {fid: (name, _resolve(parents), "folder") for fid, (name, parents) in folders.items()}
    )
    for fid, (name, parents) in files.items():
        specs[fid] = (name, _resolve(parents), "audio")
    drive = FakeDrive(config, _nodes(specs))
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
            candidates=[_sonovault(genre)] if genre else [],
            provider_calls={"_meta": {"lookup_complete": True}},
            research_incomplete=False,
        )
    return config, db, drive


class FakeSheet:
    """Minimal read-only Tracks surface: only the two calls manual_state uses."""

    def __init__(self, rows):
        base = [""] * 27
        base[0], base[1], base[14] = "Title", "Artist", "Drive ID"
        self.headers = base + ["User Genre", "User Subgenre"]
        self.rows = [list(r) for r in rows]

    def fetch_header_row(self, spreadsheet_id, range_name="Tracks!1:1"):
        return list(self.headers)

    def fetch_master_rows(self, spreadsheet_id, range_name="Tracks!A2:AA"):
        return [list(r) for r in self.rows]


def _snapshot(config, db, file_ids, cells=None):
    rows = []
    for n, fid in enumerate(file_ids):
        row = [""] * 29
        row[0], row[1], row[14] = f"Title {n}", "Artist", fid
        genre, sub = (cells or {}).get(fid, ("", ""))
        row[27], row[28] = genre, sub
        rows.append(row)
    return build_manual_snapshot(
        db,
        sheets=FakeSheet(rows),
        spreadsheet_id=config.sheet_id,
        file_ids=list(file_ids),
    )


def _plan(config, db, drive, file_ids, snapshot, **kwargs):
    return build_parent_route_batch_plan(
        config, db, drive, file_ids=list(file_ids), manual_snapshot=snapshot, **kwargs
    )


def _execute(config, db, drive, plan, snapshot=None, **kwargs):
    return execute_parent_route_batch_plan(
        config,
        db,
        drive,
        plan,
        plan["plan_sha256"],
        approve_file_ids=[i["file_id"] for i in plan["items"]],
        manual_snapshot=snapshot,
        **kwargs,
    )


# --- Caps, scope and plan-time refusals --------------------------------------------------------


def test_batch_caps_are_bounded_and_the_legacy_pilot_cap_is_untouched():
    assert BATCH_DEFAULT_ITEMS == 10
    assert BATCH_HARD_CAP_ITEMS == 25
    assert MAX_PARENT_ROUTE_ITEMS == 2  # the v2.1.6 exact-ID pilot cap is not raised


def _empty_setup(tmp_path):
    """Config + fake Drive with no files: enough to exercise plan-time refusals."""
    config = Config(tmp_path)
    db = Database(config.db_path)
    drive = FakeDrive(
        config,
        _nodes(
            {
                config.source_folder_id: ("Source", [], "folder"),
                config.vault_folder_id: ("Vault", [], "folder"),
            }
        ),
    )
    return config, db, drive


@pytest.mark.parametrize("bad", [0, -1, BATCH_HARD_CAP_ITEMS + 1, "10", 10.0, True])
def test_plan_refuses_an_out_of_range_batch_cap(tmp_path, bad):
    config, db, drive = _empty_setup(tmp_path)
    with pytest.raises(ValueError):
        build_parent_route_batch_plan(config, db, drive, max_items=bad)


def test_plan_refuses_unknown_scope_duplicate_ids_and_ids_over_the_cap(tmp_path):
    config, db, drive = _empty_setup(tmp_path)
    with pytest.raises(ValueError):
        build_parent_route_batch_plan(config, db, drive, scope="library")
    with pytest.raises(ValueError):
        build_parent_route_batch_plan(config, db, drive, file_ids=["f1", "f1"])
    with pytest.raises(ValueError):
        build_parent_route_batch_plan(config, db, drive, file_ids=["f1", "f2"], max_items=1)
    with pytest.raises(ValueError):
        build_parent_route_batch_plan(config, db, drive, file_ids=[])


def test_plan_is_always_non_authorising(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["SOURCE"])})
    plan = _plan(config, db, drive, ["f1"], _snapshot(config, db, ["f1"]))
    assert plan["mode"] == PARENT_ROUTE_BATCH_MODE
    assert plan["move_authorized"] is False
    assert plan["executable"] is False
    assert plan["items"][0]["move_authorized"] is False
    assert plan["items"][0]["executable"] is False
    assert plan["safety"]["folders_created"] is False
    assert plan["safety"]["flattens_correct_subfolders"] is False
    assert plan["plan_sha256"] == compute_parent_batch_sha256(plan)
    assert drive.moves == []


# --- Placement classification ------------------------------------------------------------------


def test_direct_source_file_is_planned_as_a_source_to_vault_move(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["SOURCE"])})
    plan = _plan(config, db, drive, ["f1"], _snapshot(config, db, ["f1"]))
    assert plan["counts"]["items"] == 1
    item = plan["items"][0]
    assert item["route_kind"] == ROUTE_SOURCE_TO_VAULT
    assert item["origin_root"] == "source"
    assert item["source_parent_id"] == config.source_folder_id
    assert item["destination_parent_id"] == HS
    assert item["parent_genre"] == "Hardstyle"
    assert item["source_parent_chain"] == []


def test_nested_source_file_is_routed_through_its_real_parent_chain(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", [NESTED])})
    plan = _plan(config, db, drive, ["f1"], _snapshot(config, db, ["f1"]))
    item = plan["items"][0]
    assert item["origin_root"] == "source"
    assert item["source_parent_id"] == NESTED
    assert item["source_parent_chain"] == [NESTED]
    assert item["destination_parent_id"] == HS


def test_multiple_parents_are_held_never_guessed(tmp_path):
    config, db, drive = _setup(
        tmp_path, {"f1": ("A - B.flac", ["SOURCE", NESTED])}
    )
    plan = _plan(config, db, drive, ["f1"], _snapshot(config, db, ["f1"]))
    assert plan["counts"]["items"] == 0
    assert plan["holds"][0]["reason"] == "multiple_parents"


def test_files_moved_outside_both_configured_roots_are_held(tmp_path):
    config, db, drive = _setup(
        tmp_path,
        {"f1": ("A - B.flac", ["SOURCE"])},
        folders={"FOREIGN": ("Other", [])},
    )
    # The inventory still knows the file, but its live parent is outside both configured roots.
    drive.nodes["f1"]["parents"] = ["FOREIGN"]
    plan = _plan(config, db, drive, ["f1"], _snapshot(config, db, ["f1"]), scope="all")
    assert plan["counts"]["items"] == 0
    assert plan["holds"][0]["reason"] == "outside_configured_roots"


def test_vault_file_in_the_correct_parent_is_a_noop(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", [HS])})
    plan = _plan(config, db, drive, ["f1"], _snapshot(config, db, ["f1"]), scope="vault")
    assert plan["counts"]["items"] == 0
    assert plan["already_correct"][0]["placement"] == "direct"
    assert plan["already_correct"][0]["destination_parent_id"] == HS


def test_vault_file_in_a_correct_subfolder_is_not_flattened(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", [HS_SUB])})
    plan = _plan(config, db, drive, ["f1"], _snapshot(config, db, ["f1"]), scope="vault")
    assert plan["counts"]["items"] == 0
    assert plan["counts"]["nested_already_correct"] == 1
    assert plan["already_correct"][0]["placement"] == "nested_under_destination"
    assert plan["already_correct"][0]["current_parent_id"] == HS_SUB
    assert drive.nodes[HS_SUB]["name"] == "Rawstyle"


def test_wrong_vault_parent_becomes_an_internal_correction(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", [HC])}, evidence={"f1": "Hardstyle"})
    plan = _plan(config, db, drive, ["f1"], _snapshot(config, db, ["f1"]), scope="vault")
    item = plan["items"][0]
    assert item["route_kind"] == ROUTE_VAULT_CORRECTION
    assert item["origin_root"] == "vault"
    assert item["source_parent_id"] == HC
    assert item["destination_parent_id"] == HS
    assert plan["counts"]["vault_correction"] == 1


def test_missing_and_ambiguous_destination_folders_are_held(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["SOURCE"])})
    snapshot = _snapshot(config, db, ["f1"])
    plan = _plan(config, db, drive, ["f1"], snapshot)
    assert plan["counts"]["items"] == 1

    drive.nodes.pop(HS)
    missing = _plan(config, db, drive, ["f1"], snapshot)
    assert missing["counts"]["items"] == 0
    assert missing["holds"][0]["reason"] == "held_missing_destination"

    drive.nodes[HS] = {"id": HS, "name": "Hardstyle", "parents": [config.vault_folder_id], "mimeType": FOLDER, "trashed": False}
    drive.nodes["VAULT_HS_2"] = {
        "id": "VAULT_HS_2",
        "name": "Hardstyle",
        "parents": [config.vault_folder_id],
        "mimeType": FOLDER,
        "trashed": False,
    }
    ambiguous = _plan(config, db, drive, ["f1"], snapshot)
    assert ambiguous["counts"]["items"] == 0
    assert ambiguous["holds"][0]["reason"] == "held_ambiguous_destination"


def test_disabled_provider_evidence_is_held_not_promoted(tmp_path):
    config, db, drive = _setup(
        tmp_path,
        {"f1": ("A - B.flac", ["SOURCE"])},
        config_hook=lambda c: c.set("DISABLED_RESEARCH_PROVIDERS", "sonovault"),
    )
    plan = _plan(config, db, drive, ["f1"], _snapshot(config, db, ["f1"]))
    assert plan["counts"]["items"] == 0
    assert plan["holds"][0]["reason"] == "parent_evidence_excluded"


def test_an_unread_sheet_holds_every_candidate(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["SOURCE"])})
    plan = build_parent_route_batch_plan(config, db, drive, file_ids=["f1"])
    assert plan["counts"]["items"] == 0
    assert plan["holds"][0]["reason"] == "manual_sheet_unavailable"
    assert plan["manual_snapshot"]["sheet_checked"] is False


@pytest.mark.parametrize(
    "scope,expected",
    [("source", {"src": "source"}), ("vault", {"vlt": "vault"}), ("all", {"src": "source", "vlt": "vault"})],
)
def test_scope_discovery_only_inspects_that_scope(tmp_path, scope, expected):
    config, db, drive = _setup(
        tmp_path,
        {
            "src": ("S - T.flac", ["SOURCE"]),
            "vlt": ("V - W.flac", [HC]),
        },
        evidence={"src": "Hardstyle", "vlt": "Hardstyle"},
    )
    plan = build_parent_route_batch_plan(
        config, db, drive, scope=scope, manual_snapshot=_snapshot(config, db, ["src", "vlt"])
    )
    assert {i["file_id"]: i["origin_root"] for i in plan["items"]} == expected
    assert {i["route_kind"] for i in plan["items"]} == {
        ROUTE_SOURCE_TO_VAULT if origin == "source" else ROUTE_VAULT_CORRECTION
        for origin in expected.values()
    }


def test_explicit_ids_outside_the_scope_are_held(tmp_path):
    config, db, drive = _setup(
        tmp_path,
        {"src": ("S - T.flac", ["SOURCE"]), "vlt": ("V - W.flac", [HC])},
        evidence={"src": "Hardstyle", "vlt": "Hardstyle"},
    )
    plan = _plan(
        config, db, drive, ["src", "vlt"], _snapshot(config, db, ["src", "vlt"]), scope="source"
    )
    assert [i["file_id"] for i in plan["items"]] == ["src"]
    rejected = [h for h in plan["holds"] if h["reason"] == "outside_scope"]
    assert len(rejected) == 1
    assert rejected[0]["file_id"] == "vlt"


def test_the_batch_stops_at_the_cap_and_defers_the_rest(tmp_path):
    files = {f"f{n:02d}": (f"A - B{n:02d}.flac", ["SOURCE"]) for n in range(12)}
    config, db, drive = _setup(tmp_path, files)
    plan = build_parent_route_batch_plan(
        config,
        db,
        drive,
        scope="source",
        max_items=10,
        manual_snapshot=_snapshot(config, db, sorted(files)),
    )
    assert plan["counts"]["items"] == 10
    assert plan["counts"]["deferred"] == 2
    assert plan["deferred"][0]["reason"] == "batch_cap_reached"


def test_explicit_ids_over_the_cap_are_refused_not_silently_truncated(tmp_path):
    files = {f"f{n:02d}": (f"A - B{n:02d}.flac", ["SOURCE"]) for n in range(12)}
    config, db, drive = _setup(tmp_path, files)
    with pytest.raises(ValueError, match="approved batch cap"):
        _plan(
            config, db, drive, sorted(files), _snapshot(config, db, sorted(files)), max_items=10
        )


def test_the_digest_binds_every_item(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["SOURCE"])})
    plan = _plan(config, db, drive, ["f1"], _snapshot(config, db, ["f1"]))
    original = plan["plan_sha256"]
    plan["items"][0]["destination_parent_id"] = HC
    assert compute_parent_batch_sha256(plan) != original


# --- Execution refusals ------------------------------------------------------------------------


def test_execute_refuses_a_tampered_digest(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["SOURCE"])})
    snapshot = _snapshot(config, db, ["f1"])
    plan = _plan(config, db, drive, ["f1"], snapshot)
    plan["items"][0]["destination_parent_id"] = HC
    with pytest.raises(RuntimeError, match="confirm-sha256"):
        execute_parent_route_batch_plan(
            config, db, drive, plan, plan["plan_sha256"], approve_file_ids=["f1"]
        )
    assert drive.moves == []


def test_execute_refuses_an_approval_set_that_differs_from_the_items(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["SOURCE"])})
    plan = _plan(config, db, drive, ["f1"], _snapshot(config, db, ["f1"]))
    with pytest.raises(RuntimeError, match="approvals"):
        execute_parent_route_batch_plan(
            config, db, drive, plan, plan["plan_sha256"], approve_file_ids=[]
        )
    with pytest.raises(RuntimeError, match="approvals"):
        execute_parent_route_batch_plan(
            config, db, drive, plan, plan["plan_sha256"], approve_file_ids=["f1", "f2"]
        )
    assert drive.moves == []


def test_execute_refuses_a_stale_destination_folder(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["SOURCE"])})
    snapshot = _snapshot(config, db, ["f1"])
    plan = _plan(config, db, drive, ["f1"], snapshot)
    drive.nodes.pop(HS)
    with pytest.raises(RuntimeError, match="stale plan"):
        _execute(config, db, drive, plan, snapshot)
    assert drive.moves == []


def _snapshot_at_row(config, db, fid, pad):
    """Same manual facts, but the ID sits ``pad`` rows lower in the Tracks sheet."""
    row = [""] * 29
    row[0], row[1], row[14] = "Title", "Artist", fid
    rows = [([""] * 29) for _ in range(pad)] + [row]
    return build_manual_snapshot(
        db, sheets=FakeSheet(rows), spreadsheet_id=config.sheet_id, file_ids=[fid]
    )


def test_a_sheet_change_between_plan_and_execute_is_stale(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["SOURCE"])})
    plan = _plan(config, db, drive, ["f1"], _snapshot_at_row(config, db, "f1", 0))
    shifted = _snapshot_at_row(config, db, "f1", 1)
    result = _execute(config, db, drive, plan, shifted)
    assert drive.moves == []
    assert result["counts"]["stale_plan"] == 1
    assert result["status"] == "failed"
    assert "re-preview" in result["items"][0]["detail"]


def test_an_unapplied_sheet_selection_between_plan_and_execute_is_held(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["SOURCE"])})
    plan = _plan(config, db, drive, ["f1"], _snapshot(config, db, ["f1"]))
    # A dropdown selection with no durable lock yet is explicit intent, not applied authority.
    selected = _snapshot(config, db, ["f1"], cells={"f1": ("Hardstyle", "Rawstyle")})
    result = _execute(config, db, drive, plan, selected)
    assert drive.moves == []
    assert result["counts"]["held_recheck"] == 1
    assert "manual_intent_not_applied" in result["items"][0]["detail"]


# --- Execution ---------------------------------------------------------------------------------


def test_execute_moves_a_nested_source_file_and_commits_local_membership(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", [NESTED])})
    snapshot = _snapshot(config, db, ["f1"])
    plan = _plan(config, db, drive, ["f1"], snapshot)
    result = _execute(config, db, drive, plan, snapshot)

    assert result["status"] == "applied"
    assert result["counts"]["moved"] == 1
    assert drive.moves == [("f1", HS, NESTED)]
    item = result["items"][0]
    assert item["state"] == "moved"
    assert item["attempts"] == 1
    assert item["local_membership"] == "updated"
    track = db.get_track("f1")
    assert track.parent_id == HS
    assert track.is_live_source is False
    assert drive.forbidden_calls == []


def test_execute_corrects_a_wrong_vault_parent_and_stays_in_the_vault(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", [HC])})
    snapshot = _snapshot(config, db, ["f1"])
    plan = _plan(config, db, drive, ["f1"], snapshot, scope="vault")
    result = _execute(config, db, drive, plan, snapshot)

    assert result["counts"]["moved"] == 1
    assert drive.moves == [("f1", HS, HC)]
    track = db.get_track("f1")
    assert track.parent_id == HS
    assert track.is_live_source is False


def test_execute_is_a_noop_when_the_file_is_already_in_place(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["SOURCE"])})
    snapshot = _snapshot(config, db, ["f1"])
    plan = _plan(config, db, drive, ["f1"], snapshot)
    # A concurrent move put the file in the destination after the plan was approved.
    drive.nodes["f1"]["parents"] = [HS]
    result = _execute(config, db, drive, plan, snapshot)
    assert drive.moves == []
    assert result["counts"]["already_correct"] == 1
    assert result["status"] == "noop"
    assert result["items"][0]["local_membership"] == "not_required"


def test_a_remote_timeout_before_apply_is_reconciled_without_a_retry(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["SOURCE"])})
    snapshot = _snapshot(config, db, ["f1"])
    plan = _plan(config, db, drive, ["f1"], snapshot)
    drive.fail_move_before = {"f1"}
    result = _execute(config, db, drive, plan, snapshot)

    assert len(drive.moves) == 1
    assert result["items"][0]["attempts"] == 1
    assert result["items"][0]["state"] == "unknown_needs_reconcile"
    assert result["status"] == "failed"
    assert db.get_track("f1").parent_id == config.source_folder_id


def test_a_remote_timeout_after_apply_is_reconciled_as_moved(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["SOURCE"])})
    snapshot = _snapshot(config, db, ["f1"])
    plan = _plan(config, db, drive, ["f1"], snapshot)
    drive.fail_move_after = {"f1"}
    result = _execute(config, db, drive, plan, snapshot)

    assert len(drive.moves) == 1
    item = result["items"][0]
    assert item["state"] == "moved"
    assert "reconciled after transport error" in item["detail"]
    assert item["local_membership"] == "updated"
    assert db.get_track("f1").parent_id == HS


def test_a_readback_mismatch_is_unknown_not_success(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["SOURCE"])})
    snapshot = _snapshot(config, db, ["f1"])
    plan = _plan(config, db, drive, ["f1"], snapshot)
    drive.tamper_after = {"f1": [config.source_folder_id]}
    result = _execute(config, db, drive, plan, snapshot)

    assert result["items"][0]["state"] == "unknown_needs_reconcile"
    assert "readback did not confirm" in result["items"][0]["detail"]
    assert db.get_track("f1").parent_id == config.source_folder_id


def test_a_local_commit_failure_preserves_a_pending_repair(tmp_path, monkeypatch):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["SOURCE"])})
    snapshot = _snapshot(config, db, ["f1"])
    plan = _plan(config, db, drive, ["f1"], snapshot)

    def _boom(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(db, "mark_track_moved", _boom)
    result = _execute(config, db, drive, plan, snapshot)

    item = result["items"][0]
    assert item["state"] == "moved"
    assert item["local_membership"] == "failed"
    assert item["needs_local_repair"] is True
    assert result["needs_local_repair"] == ["f1"]
    journal = db.get_rollback_manifest(result["manifest_id"])
    assert journal["items"]["f1"]["needs_local_repair"] is True
    assert "database is locked" in journal["items"]["f1"]["local_membership_error"]


def test_a_partial_batch_leaves_unrelated_files_alone(tmp_path):
    config, db, drive = _setup(
        tmp_path,
        {
            "f1": ("A - B.flac", ["SOURCE"]),
            "f2": ("C - D.flac", ["SOURCE"]),
            "other": ("E - F.flac", ["SOURCE"]),
        },
    )
    snapshot = _snapshot(config, db, ["f1", "f2", "other"])
    plan = _plan(config, db, drive, ["f1", "f2"], snapshot)
    drive.nodes["f2"]["parents"] = [HC]  # changed after approval
    result = _execute(config, db, drive, plan, snapshot)

    assert result["status"] == "partial"
    assert result["counts"]["moved"] == 1
    assert result["counts"]["conflict"] == 1
    assert [m[0] for m in drive.moves] == ["f1"]
    assert drive.nodes["other"]["parents"] == [config.source_folder_id]
    assert db.get_track("other").parent_id == config.source_folder_id


def test_execution_only_ever_patches_a_parent(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["SOURCE"])})
    snapshot = _snapshot(config, db, ["f1"])
    plan = _plan(config, db, drive, ["f1"], snapshot)
    _execute(config, db, drive, plan, snapshot)
    assert [m[0] for m in drive.mutations] == ["move"]
    assert drive.forbidden_calls == []
    assert drive.nodes["f1"]["name"] == "A - B.flac"


def test_execute_resumes_a_journal_without_repeating_a_verified_move(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["SOURCE"])})
    snapshot = _snapshot(config, db, ["f1"])
    plan = _plan(config, db, drive, ["f1"], snapshot)
    first = _execute(config, db, drive, plan, snapshot)
    second = _execute(config, db, drive, plan, snapshot)
    assert first["counts"]["moved"] == 1
    assert len(drive.moves) == 1
    assert second["items"][0]["state"] == "moved"
    assert second["status"] == "applied"


# --- Rollback ----------------------------------------------------------------------------------


def test_rollback_of_an_internal_vault_move_restores_the_original_vault_parent(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", [HC])})
    snapshot = _snapshot(config, db, ["f1"])
    plan = _plan(config, db, drive, ["f1"], snapshot, scope="vault")
    executed = _execute(config, db, drive, plan, snapshot)
    assert executed["counts"]["moved"] == 1

    rollback = build_batch_rollback_plan(db, executed["manifest_id"])
    item = rollback["items"][0]
    assert rollback["mode"] == PARENT_ROUTE_BATCH_ROLLBACK_MODE
    assert item["restore_kind"] == "vault_parent"
    assert item["original_parent_id"] == HC
    assert item["current_parent_id"] == HS
    assert rollback["plan_sha256"]

    restored = execute_batch_rollback_plan(
        config, db, drive, rollback, rollback["plan_sha256"]
    )
    assert restored["status"] == "applied"
    assert restored["counts"]["restored"] == 1
    assert drive.nodes["f1"]["parents"] == [HC]
    track = db.get_track("f1")
    assert track.parent_id == HC
    assert track.is_live_source is False  # still a Vault track, never relabelled as source


def test_rollback_of_a_source_move_restores_source_membership(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", [NESTED])})
    snapshot = _snapshot(config, db, ["f1"])
    plan = _plan(config, db, drive, ["f1"], snapshot)
    executed = _execute(config, db, drive, plan, snapshot)

    rollback = build_batch_rollback_plan(db, executed["manifest_id"])
    assert rollback["items"][0]["restore_kind"] == "source_parent"
    assert rollback["items"][0]["original_parent_id"] == NESTED
    restored = execute_batch_rollback_plan(config, db, drive, rollback, rollback["plan_sha256"])
    assert restored["counts"]["restored"] == 1
    assert drive.nodes["f1"]["parents"] == [NESTED]
    track = db.get_track("f1")
    assert track.parent_id == NESTED
    assert track.is_live_source is True


def test_rollback_plan_skips_items_the_journal_never_verified(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["SOURCE"])})
    snapshot = _snapshot(config, db, ["f1"])
    plan = _plan(config, db, drive, ["f1"], snapshot)
    executed = _execute(config, db, drive, plan, snapshot)
    journal = db.get_rollback_manifest(executed["manifest_id"])
    journal["items"]["f1"]["state"] = "unknown_needs_reconcile"
    db.save_rollback_manifest(executed["manifest_id"], "failed", journal)

    rollback = build_batch_rollback_plan(db, executed["manifest_id"])
    assert rollback["items"] == []
    assert rollback["skipped"][0]["reason"] == "journal_state_unknown_needs_reconcile"


def test_rollback_plan_refuses_a_foreign_journal(tmp_path):
    config, db, _drive = _setup(tmp_path, {"f1": ("A - B.flac", ["SOURCE"])})
    db.save_rollback_manifest("drive_move_execution_deadbeef", "applied", {"kind": "drive_move_execution", "items": {}})
    with pytest.raises(RuntimeError, match="No parent-route batch journal"):
        build_batch_rollback_plan(db, "drive_move_execution_deadbeef")


def test_rollback_refuses_a_tampered_digest(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", [HC])})
    snapshot = _snapshot(config, db, ["f1"])
    plan = _plan(config, db, drive, ["f1"], snapshot, scope="vault")
    executed = _execute(config, db, drive, plan, snapshot)
    rollback = build_batch_rollback_plan(db, executed["manifest_id"])
    rollback["items"][0]["original_parent_id"] = "GUESSED"
    with pytest.raises(RuntimeError, match="confirm-sha256"):
        execute_batch_rollback_plan(config, db, drive, rollback, rollback["plan_sha256"])


def test_the_journal_kind_is_distinct_from_the_legacy_pilot(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("A - B.flac", ["SOURCE"])})
    snapshot = _snapshot(config, db, ["f1"])
    plan = _plan(config, db, drive, ["f1"], snapshot)
    result = _execute(config, db, drive, plan, snapshot)
    journal = db.get_rollback_manifest(result["manifest_id"])
    assert journal["kind"] == BATCH_JOURNAL_KIND
    assert result["manifest_id"].startswith(BATCH_JOURNAL_KIND)


def test_manual_sheet_subgenre_routes_into_an_existing_nested_folder(tmp_path):
    config, db, drive = _setup(tmp_path, {"f1": ("Track.flac", ["SOURCE"])})
    # subgenre-sync/manual-classify persist Sheet intent as durable USER_LOCKED decisions; routing
    # never treats raw Sheet text as authority on its own.
    with db._get_connection() as conn:
        for field, value in (("genre", "Hardstyle"), ("subgenre", "Rawstyle")):
            conn.execute(
                "INSERT OR REPLACE INTO field_decisions "
                "(file_id, field_name, value, level, state, reason, updated_utc) "
                "VALUES (?, ?, ?, 'USER', 'USER_LOCKED', 'sheet_subgenre_sync', '2026-12-08T00:00:00Z')",
                ("f1", field, value),
            )
    snapshot = _snapshot(config, db, ["f1"], cells={"f1": ("Hardstyle", "Rawstyle")})
    plan = _plan(config, db, drive, ["f1"], snapshot)
    assert len(plan["items"]) == 1
    item = plan["items"][0]
    assert item["destination_parent_id"] == HS_SUB
    assert item["destination_nested"] is True
    assert plan["safety"]["flattens_correct_subfolders"] is False
