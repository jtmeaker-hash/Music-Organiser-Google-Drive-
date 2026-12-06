"""v2.1.6: one routing contract and the opt-in parent-only route path.

The v2.1.5 device evidence had a validation export that called 190 records parent-route eligible
while the live move plan held 110 of them, 78 with the generic reason ``missing_genre_evidence`` and
all with a MEDIUM SonoVault-backed validation genre. The surfaces were each internally consistent but
filtered candidates differently. These tests pin the shared contract, the explicit exclusion reasons
and the bounded, digest-bound parent-only executor that makes a reviewed single-source parent usable
without silently promoting every provisional row.

All Drive and database access is faked/local: no Google client, no network, no production write.
"""
from pathlib import Path

import pytest

from musicvault.cli.commands import run_route_compare, run_routing_explain
from musicvault.config import Config
from musicvault.core.drive_moves import (
    MAX_PARENT_ROUTE_ITEMS,
    PARENT_ROUTE_MODE,
    build_parent_route_plan,
    compute_parent_route_sha256,
    execute_parent_route_plan,
)
from musicvault.core.inventory import scan_root
from musicvault.core.manual_state import build_manual_snapshot
from musicvault.core.route_compare import compare_exports
from musicvault.core.routing import (
    CONTRACT_VERSION,
    assess_route,
    candidate_exclusions,
    destination_layer,
)
from musicvault.db import Database
from musicvault.models import Candidate, TrackMetadata

VAULT_HS = "VAULT_HS"
VAULT_HC = "VAULT_HC"


class FakeDrive:
    """In-memory Drive with the exact surface the parent-route workflow uses."""

    def __init__(self, config, items, folders=None):
        self.source = config.source_folder_id
        self.vault = config.vault_folder_id
        self.items = {
            str(i["id"]): {"id": str(i["id"]), "name": i["name"], "parents": list(i["parents"])}
            for i in items
        }
        self.folders = {"Hardstyle": [VAULT_HS], "Hardcore": [VAULT_HC]} if folders is None else folders
        self.move_attempts = []
        self.mutation_calls = []
        self.behaviour = {}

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

    def inspect_file(self, file_id):
        it = self.items[file_id]
        return {
            "id": it["id"],
            "name": it["name"],
            "parents": list(it["parents"]),
            "mimeType": "audio/flac",
            "trashed": False,
        }

    def move_file(self, file_id, new_parent_id, old_parent_id, allow_live_writes=False):
        if not allow_live_writes:
            raise RuntimeError("live moves disabled")
        self.move_attempts.append((file_id, new_parent_id, old_parent_id))
        if self.behaviour.get(file_id) == "raise_before":
            raise TimeoutError("simulated transport failure before apply")
        it = self.items[file_id]
        if old_parent_id not in it["parents"]:
            raise RuntimeError("source parent mismatch")
        it["parents"] = [p for p in it["parents"] if p != old_parent_id] + [new_parent_id]
        if self.behaviour.get(file_id) == "raise_after":
            raise TimeoutError("server applied the change but the response was lost")
        return {"id": file_id, "name": it["name"], "parents": list(it["parents"])}


def _sonovault(genre="Hardstyle", *, verification="Duration supported", version="v1"):
    return Candidate(
        provider="SonoVault",
        title="Track",
        artists=["Artist"],
        duration=180.0,
        genre=[genre],
        verification=verification,
        source_family="sonovault",
        match_confidence="exact",
        genre_evidence_kind="recording_specific",
        content_version=version,
    )


def _setup(tmp_path, file_ids, *, candidates=None, folders=None):
    config = Config(tmp_path)
    db = Database(config.db_path)
    items = [
        {"id": fid, "name": f"Artist - Title {n}.flac", "parents": [config.source_folder_id]}
        for n, fid in enumerate(file_ids)
    ]
    drive = FakeDrive(config, items, folders=folders)
    scan_root(db, drive, config.source_folder_id, "source")
    scan_root(db, drive, config.vault_folder_id, "destination")
    for n, fid in enumerate(file_ids):
        db.update_hydration_result(
            fid,
            "success",
            "v1",
            method="filename_hint",
            metadata=TrackMetadata(version="v1", artist="Artist", title=f"Title {n}", duration=180.0),
        )
        cands = candidates if candidates is not None else [_sonovault()]
        db.update_research_result(
            fid,
            status="success",
            version="v1",
            candidates=cands,
            provider_calls={"_meta": {"lookup_complete": True}},
            research_incomplete=False,
        )
    return config, db, drive


class FakeSheet:
    """Minimal read-only Tracks surface: the two calls manual_state actually uses."""

    def __init__(self, rows, headers=None):
        self.rows = [list(r) for r in rows]
        base = [""] * 27
        base[0], base[1], base[14] = "Title", "Artist", "Drive ID"
        self.headers = headers if headers is not None else base + ["User Genre", "User Subgenre"]

    def fetch_header_row(self, spreadsheet_id, range_name="Tracks!1:1"):
        return list(self.headers)

    def fetch_master_rows(self, spreadsheet_id, range_name="Tracks!A2:AA"):
        return [list(r) for r in self.rows]


def _sheet_rows(file_ids, cells=None):
    rows = []
    for n, fid in enumerate(file_ids):
        row = [""] * 29
        row[0], row[1], row[14] = f"Title {n}", "Artist", fid
        genre, sub = (cells or {}).get(fid, ("", ""))
        row[27], row[28] = genre, sub
        rows.append(row)
    return rows


def _snapshot(config, db, file_ids, cells=None):
    return build_manual_snapshot(
        db,
        sheets=FakeSheet(_sheet_rows(file_ids, cells)),
        spreadsheet_id=config.sheet_id,
        file_ids=list(file_ids),
    )


def _route(config, db, fid, **kwargs):
    track = db.get_track(fid)
    return assess_route(
        track,
        db.get_candidates(fid),
        research_state="complete",
        **kwargs,
    )


# --- The shared contract -----------------------------------------------------------------------


def test_single_source_medium_is_parent_eligible_but_needs_explicit_review(tmp_path):
    config, db, _drive = _setup(tmp_path, ["f1"])
    routing = _route(config, db, "f1")

    assert routing["contract_version"] == CONTRACT_VERSION
    assert routing["metadata"]["genre"] == "Hardstyle"
    assert routing["metadata"]["genre_confidence"] == "MEDIUM"
    assert routing["identity"]["status"] == "duration_supported"
    assert routing["parent_route"]["eligible"] is True
    assert routing["parent_route"]["parent"] == "Hardstyle"
    assert routing["approval"]["eligible"] is True
    assert routing["approval"]["explicit_review_required"] is True
    assert routing["approval"]["reason"] == "explicit_review_required"
    # Offline, destination/execution are not claimed.
    assert routing["destination"]["status"] == "not_checked"
    assert routing["execution"]["eligible"] is False
    assert routing["decision_digest"]


def test_corroborated_parent_does_not_require_explicit_review(tmp_path):
    candidates = [
        _sonovault(),
        Candidate(
            provider="Discogs release",
            title="Track",
            artists=["Artist"],
            duration=180.0,
            genre=["Hardstyle"],
            verification="Duration supported",
            source_family="discogs",
            match_confidence="exact",
            genre_evidence_kind="recording_specific",
            content_version="v1",
        ),
    ]
    config, db, _drive = _setup(tmp_path, ["f1"], candidates=candidates)
    routing = _route(config, db, "f1")

    assert routing["parent_route"]["eligible"] is True
    assert routing["approval"]["explicit_review_required"] is False
    assert routing["approval"]["reason"] == "ready"


def test_disabled_provider_policy_attributes_the_missing_parent(tmp_path):
    """This is the v2.1.5 78-case shape: validation saw the candidate, the planner filtered it."""
    config, db, _drive = _setup(tmp_path, ["f1"])
    routing = _route(config, db, "f1", disabled_families={"sonovault"})

    assert routing["parent_route"]["eligible"] is False
    assert routing["parent_route"]["reason"] == "parent_evidence_excluded"
    assert routing["parent_route"]["evidence_available"] is False
    assert routing["evidence"]["excluded"]["by_reason"] == {"provider_disabled_by_policy": 1}
    assert routing["evidence"]["excluded_candidates"][0]["family"] == "sonovault"
    # No destination/execution can be constructed from excluded evidence.
    assert routing["approval"]["eligible"] is False


def test_content_version_mismatch_is_excluded_not_silently_used(tmp_path):
    config, db, _drive = _setup(tmp_path, ["f1"])
    track = db.get_track("f1")
    # The storage layer normalises candidate content_version, so exercise the exact filter input.
    old = _sonovault(version="v0")
    usable, excluded = candidate_exclusions(track, [old])
    assert usable == []
    assert excluded[0]["reason"] == "content_version_mismatch"

    routing = assess_route(track, [old], research_state="complete")
    assert routing["parent_route"]["eligible"] is False
    assert routing["parent_route"]["reason"] == "parent_evidence_excluded"
    assert routing["evidence"]["excluded"]["by_reason"] == {"content_version_mismatch": 1}


def test_stale_and_wikidata_candidates_are_excluded_with_reasons(tmp_path):
    config, db, _drive = _setup(tmp_path, ["f1"])
    track = db.get_track("f1")
    stale = _sonovault()
    stale.is_stale = True
    wiki = Candidate(
        provider="Wikidata",
        title="Track",
        artists=["Artist"],
        genre=["Hardstyle"],
        verification="Review only (inferred)",
        source_family="wikidata",
        content_version="v1",
    )
    usable, excluded = candidate_exclusions(track, [stale, wiki])
    assert usable == []
    assert {e["reason"] for e in excluded} == {"stale_evidence", "wikidata_inferred_evidence"}


def test_destination_layers_never_guess_a_folder():
    folders = {"Hardstyle": [VAULT_HS], "Hardcore": [VAULT_HC], "House": [VAULT_HS, "VAULT_HS2"]}
    assert destination_layer("Hardstyle", parents=["SRC"], vault_folders=folders, source_folder_id="SRC")["status"] == "resolved_existing_vault_folder"
    assert destination_layer("Techno", parents=["SRC"], vault_folders=folders, source_folder_id="SRC")["status"] == "held_missing_destination"
    assert destination_layer("House", parents=["SRC"], vault_folders=folders, source_folder_id="SRC")["status"] == "held_ambiguous_destination"
    assert destination_layer("Hardstyle", parents=[VAULT_HS], vault_folders=folders, source_folder_id="SRC")["status"] == "already_in_destination"
    assert (
        destination_layer(
            "Hardstyle",
            parents=["SRC"],
            vault_folders=folders,
            source_folder_id="SRC",
            allowlist_folder_ids=["SOMETHING_ELSE"],
        )["status"]
        == "held_not_allowlisted"
    )
    assert destination_layer("Hardstyle", parents=["SRC"], vault_folders=None, source_folder_id="SRC")["status"] == "not_checked"


# --- Parent-only plan -------------------------------------------------------------------------


def test_parent_route_plan_is_read_only_and_per_id(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])
    plan = build_parent_route_plan(
        db,
        config,
        drive,
        source_folder_id=config.source_folder_id,
        vault_folder_id=config.vault_folder_id,
        file_ids=["f1"],
        manual_snapshot=_snapshot(config, db, ["f1"]),
    )

    assert plan["mode"] == PARENT_ROUTE_MODE
    assert plan["contract_version"] == CONTRACT_VERSION
    assert plan["move_authorized"] is False
    assert plan["executable"] is False
    assert plan["counts"]["items"] == 1
    item = plan["items"][0]
    assert item["route_kind"] == "parent_only"
    assert item["parent_genre"] == "Hardstyle"
    assert item["destination_parent_id"] == VAULT_HS
    assert item["subgenre"] == "needs_review"
    assert item["explicit_review_required"] is True
    assert item["move_authorized"] is False
    assert item["decision_digest"]
    assert plan["plan_sha256"] == compute_parent_route_sha256(plan)
    assert drive.mutation_calls == []


def test_parent_route_plan_refuses_scope_expansion_and_duplicates(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1", "f2"])
    with pytest.raises(ValueError):
        build_parent_route_plan(
            db, config, drive,
            source_folder_id=config.source_folder_id,
            vault_folder_id=config.vault_folder_id,
            file_ids=[],
            manual_snapshot=_snapshot(config, db, ["f1", "f2"]),
        )
    with pytest.raises(ValueError):
        build_parent_route_plan(
            db, config, drive,
            source_folder_id=config.source_folder_id,
            vault_folder_id=config.vault_folder_id,
            file_ids=["f1", "f1"],
            manual_snapshot=_snapshot(config, db, ["f1", "f2"]),
        )
    with pytest.raises(ValueError):
        build_parent_route_plan(
            db, config, drive,
            source_folder_id=config.source_folder_id,
            vault_folder_id=config.vault_folder_id,
            file_ids=["f1", "f2", "f3"],
            manual_snapshot=_snapshot(config, db, ["f1", "f2"]),
        )
    assert MAX_PARENT_ROUTE_ITEMS == 2


def test_parent_route_plan_holds_an_unlisted_or_unverified_id(tmp_path):
    config, db, drive = _setup(
        tmp_path,
        ["f1", "f2"],
        candidates=[_sonovault(verification="Text only")],
    )
    # f2 is still in inventory but the live direct listing no longer returns it.
    drive.items["f2"]["parents"] = ["SOMEWHERE_ELSE"]
    plan = build_parent_route_plan(
        db, config, drive,
        source_folder_id=config.source_folder_id,
        vault_folder_id=config.vault_folder_id,
        file_ids=["f1", "f2"],
        manual_snapshot=_snapshot(config, db, ["f1", "f2"]),
    )
    reasons = {h["reason"] for h in plan["holds"]}
    assert "not_in_live_source" in reasons
    assert "recording_identity_not_verified" in reasons
    assert plan["counts"]["items"] == 0


def test_parent_route_plan_holds_missing_destination(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"], candidates=[_sonovault(genre="Techno")])
    plan = build_parent_route_plan(
        db, config, drive,
        source_folder_id=config.source_folder_id,
        vault_folder_id=config.vault_folder_id,
        file_ids=["f1"],
        manual_snapshot=_snapshot(config, db, ["f1"]),
    )
    assert plan["counts"]["items"] == 0
    assert {h["reason"] for h in plan["holds"]} == {"held_missing_destination"}


# --- Parent-only execution --------------------------------------------------------------------


def _plan(config, db, drive, ids=("f1",)):
    return build_parent_route_plan(
        db, config, drive,
        source_folder_id=config.source_folder_id,
        vault_folder_id=config.vault_folder_id,
        file_ids=list(ids),
        manual_snapshot=_snapshot(config, db, list(ids)),
    )


def test_execute_requires_exact_digest_and_every_id(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])
    plan = _plan(config, db, drive)
    journal = tmp_path / "journal.json"

    with pytest.raises(RuntimeError, match="confirm-sha256"):
        execute_parent_route_plan(
            config, db, drive, plan, "0" * 64,
            approve_file_ids=["f1"], manual_snapshot=_snapshot(config, db, ["f1"]), journal_path=journal,
        )
    with pytest.raises(RuntimeError, match="approvals must name exactly"):
        execute_parent_route_plan(
            config, db, drive, plan, plan["plan_sha256"],
            approve_file_ids=[], manual_snapshot=_snapshot(config, db, ["f1"]), journal_path=journal,
        )
    with pytest.raises(RuntimeError, match="approvals must name exactly"):
        execute_parent_route_plan(
            config, db, drive, plan, plan["plan_sha256"],
            approve_file_ids=["f1", "other"], manual_snapshot=_snapshot(config, db, ["f1"]), journal_path=journal,
        )
    assert drive.move_attempts == []


def test_execute_moves_and_verifies_readback(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])
    plan = _plan(config, db, drive)
    journal = tmp_path / "journal.jsonl"

    result = execute_parent_route_plan(
        config, db, drive, plan, plan["plan_sha256"],
        approve_file_ids=["f1"], manual_snapshot=_snapshot(config, db, ["f1"]), journal_path=journal,
    )

    assert result["status"] == "applied"
    assert result["counts"]["moved"] == 1
    assert drive.items["f1"]["parents"] == [VAULT_HS]
    assert journal.is_file()
    assert db.get_rollback_manifest(result["manifest_id"])["status"] == "applied"


def test_repeat_execution_is_an_idempotent_noop(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])
    plan = _plan(config, db, drive)
    journal = tmp_path / "journal.jsonl"
    first = execute_parent_route_plan(
        config, db, drive, plan, plan["plan_sha256"],
        approve_file_ids=["f1"], manual_snapshot=_snapshot(config, db, ["f1"]), journal_path=journal,
    )
    second = execute_parent_route_plan(
        config, db, drive, plan, plan["plan_sha256"],
        approve_file_ids=["f1"], manual_snapshot=_snapshot(config, db, ["f1"]), journal_path=journal,
    )
    assert first["counts"]["moved"] == 1
    # The journal already proved the move; a repeat neither re-moves nor pretends it is a new no-op.
    assert second["counts"]["moved"] == 1
    assert len(drive.move_attempts) == 1


def test_changed_evidence_fails_closed_without_a_move(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])
    plan = _plan(config, db, drive)
    # Evidence changes after approval (e.g. research updated the candidate).
    db.update_research_result(
        "f1",
        status="success",
        version="v1",
        candidates=[_sonovault(genre="Hardcore")],
        provider_calls={"_meta": {"lookup_complete": True}},
        research_incomplete=False,
    )
    result = execute_parent_route_plan(
        config, db, drive, plan, plan["plan_sha256"],
        approve_file_ids=["f1"], manual_snapshot=_snapshot(config, db, ["f1"]), journal_path=tmp_path / "j.jsonl",
    )
    assert result["status"] == "failed"
    assert result["counts"]["stale_plan"] == 1
    assert drive.move_attempts == []


def test_unknown_transport_outcome_is_not_retried(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])
    plan = _plan(config, db, drive)
    drive.behaviour["f1"] = "raise_before"
    result = execute_parent_route_plan(
        config, db, drive, plan, plan["plan_sha256"],
        approve_file_ids=["f1"], manual_snapshot=_snapshot(config, db, ["f1"]), journal_path=tmp_path / "j.jsonl",
    )
    assert result["counts"]["unknown_needs_reconcile"] == 1
    assert len(drive.move_attempts) == 1  # one attempt, never a retry


def test_transport_error_after_server_apply_is_reconciled(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])
    plan = _plan(config, db, drive)
    drive.behaviour["f1"] = "raise_after"
    result = execute_parent_route_plan(
        config, db, drive, plan, plan["plan_sha256"],
        approve_file_ids=["f1"], manual_snapshot=_snapshot(config, db, ["f1"]), journal_path=tmp_path / "j.jsonl",
    )
    assert result["counts"]["moved"] == 1
    assert len(drive.move_attempts) == 1


# --- Offline comparison of the two device exports ---------------------------------------------


def test_route_compare_attributes_each_difference():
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
    assert report["counts"]["consistent"] == 2  # item + parent proposal
    assert report["categories"]["planner_missing_parent"] == 1
    assert report["categories"]["validation_not_eligible"] == 1
    assert report["counts"]["not_in_plan_scope"] == 0
    assert report["write_performed"] is False
    assert [r["file_id"] for r in report["samples"]["planner_missing_parent"]] == ["d"]


def test_route_compare_marks_missing_records_as_scoped_out_not_contradictions():
    validation = {"records": [{"file_id": "a", "parent_route_eligible": True}]}
    plan = {"items": [], "holds": [], "parent_route_preview": {"proposals": []}}
    report = compare_exports(validation, plan)
    assert report["categories"]["not_in_live_plan_scope"] == 1
    assert report["counts"]["differing"] == 1
    assert "not_in_live_plan_scope" in " ".join(report["notes"])


def test_route_compare_cli_writes_an_export(tmp_path):
    import json

    validation_path = tmp_path / "validate.json"
    plan_path = tmp_path / "plan.json"
    out = tmp_path / "compare.json"
    validation_path.write_text(json.dumps({"records": []}), encoding="utf-8")
    plan_path.write_text(json.dumps({"items": [], "holds": []}), encoding="utf-8")
    report = run_route_compare(validation_path=validation_path, plan_path=plan_path, export_json=out)
    assert report["mode"] == "read_only_export_comparison"
    assert json.loads(Path(out).read_text(encoding="utf-8"))["counts"]["validation_records"] == 0


# --- CLI wiring --------------------------------------------------------------------------------


def test_routing_explain_cli_is_offline_and_reports_layers(tmp_path, capsys):
    config, db, _drive = _setup(tmp_path, ["f1"])
    out = tmp_path / "routing.json"
    payload = run_routing_explain(config, db, file_ids=["f1"], export_json=out)
    assert payload["network_requests"] == 0
    assert payload["db_mutations"] == 0
    assert payload["records"][0]["parent_route"]["eligible"] is True
    printed = capsys.readouterr().out
    assert "parent route: eligible" in printed
    assert Path(out).is_file()


def test_routing_explain_refuses_an_empty_scope(tmp_path):
    config, db, _drive = _setup(tmp_path, ["f1"])
    with pytest.raises(RuntimeError, match="scope never expands"):
        run_routing_explain(config, db, file_ids=[])
