"""v2.2.2 P0: database-driven Vault folder planning.

Production had 1,395 tracks inside the Vault but planned almost none of them: the planner filtered
``root_membership.role='vault'`` (the contract stores ``destination``), inner-joined an often empty
``field_decisions`` table, and did not understand routing's ``parent_genre`` key. These tests pin the
shared-contract behaviour and the missing-folder-to-actionable-work path.
"""
from __future__ import annotations

from musicvault.core.vault_folders import (
    STATUS_CREATE,
    STATUS_DUPLICATE_CONFLICT,
    STATUS_EXISTS,
    plan_folder_creation,
    plan_from_database,
    plan_from_route_plan,
)
from musicvault.db import Database
from musicvault.models import Candidate

NOW = "2026-12-08T00:00:00Z"


def _seed_tracks(db, ids, role):
    with db._get_connection() as conn, conn:
        conn.executemany(
            "INSERT INTO tracks (file_id, name, artist, title, duration, version, quarantined) "
            "VALUES (?, ?, 'Artist', 'Track', 180.0, 'v1', 0)",
            [(fid, f"{fid}.flac") for fid in ids],
        )
        conn.executemany(
            "INSERT INTO root_membership (role, root_id, file_id, parent_id, path_json, scan_id) "
            "VALUES (?, 'root', ?, '', '[]', 1)",
            [(role, fid) for fid in ids],
        )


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


def test_all_scope_evaluates_900_source_plus_1395_destination(tmp_path):
    db = Database(tmp_path / "lib.db")
    _seed_tracks(db, [f"s{i}" for i in range(900)], "source")
    _seed_tracks(db, [f"d{i}" for i in range(1395)], "destination")

    plan = plan_from_database(db, vault_folder_id="vault", scope="all")
    membership = plan["counts"]["scope_membership"]
    assert membership["source"] == 900
    assert membership["vault"] == 1395
    assert membership["union"] == 2295
    assert plan["counts"]["evaluated_tracks"] == 2295


def test_vault_scope_uses_destination_role_not_a_vault_literal(tmp_path):
    db = Database(tmp_path / "lib.db")
    _seed_tracks(db, ["s1"], "source")
    _seed_tracks(db, ["d1"], "destination")
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES ('d1', 'genre', 'Hardcore', 'HIGH', 'HIGH_LOCKED', 'auto', ?)",
            (NOW,),
        )

    vault = plan_from_database(db, vault_folder_id="vault", scope="vault")
    assert vault["counts"]["records"] == 1
    assert vault["counts"]["scope_membership"]["vault"] == 1
    assert vault["items"][0]["folder_name"] == "Hardcore"
    assert vault["items"][0]["classification_sources"] == ["field_decisions:HIGH_LOCKED"]

    source = plan_from_database(db, vault_folder_id="vault", scope="source")
    assert source["counts"]["records"] == 0


def test_empty_field_decisions_with_usable_candidate_still_plans(tmp_path):
    db = Database(tmp_path / "lib.db")
    _seed_tracks(db, ["f1"], "source")
    db.save_candidates("f1", [_candidate("Hardstyle")], "v1")
    with db._get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM field_decisions").fetchone()[0] == 0

    plan = plan_from_database(db, vault_folder_id="vault", scope="all")
    assert plan["counts"]["records"] == 1
    assert plan["counts"]["classified_tracks"] == 1
    assert plan["counts"]["field_decisions_required"] is False
    assert plan["items"][0]["folder_name"] == "Hardstyle"
    assert plan["items"][0]["status"] == STATUS_CREATE
    assert plan["items"][0]["classification_sources"][0].startswith("resolver:medium:")


def test_route_plan_parent_genre_and_held_missing_folder_become_create_items():
    payload = {
        "items": [
            {
                "file_id": "f1",
                "name": "Track",
                "parent_genre": "Hardstyle",
                "identity_verification": "verified",
            }
        ],
        "holds": [
            {
                "file_id": "f2",
                "name": "Held",
                "reason": "held_missing_destination",
                "parent_genre": "Hardcore",
                "subgenre": "Frenchcore",
                "identity_verification": "verified",
            },
            {
                "file_id": "f3",
                "name": "Weak",
                "reason": "held_missing_destination",
                "parent_genre": "Techno",
                "identity_verification": "text_only",
            },
        ],
    }
    plan = plan_from_route_plan(payload, vault_folder_id="vault")
    assert plan["counts"]["route_records"] == 2
    assert plan["counts"]["held_route_records"] == 1
    assert {i["path"] for i in plan["items"]} == {
        "Hardstyle",
        "Hardcore",
        "Hardcore/Frenchcore",
    }
    assert all(i["status"] == STATUS_CREATE for i in plan["items"])
    assert "f3" not in {
        fid for item in plan["items"] for fid in item["file_ids"]
    }


def test_duplicate_existing_folder_is_a_conflict_not_a_second_creation():
    plan = plan_folder_creation(
        vault_folder_id="vault",
        records=[{"file_id": "f1", "parent_genre": "Hardstyle"}],
        existing_folders={"Hardstyle": ["a", "b"]},
    )
    item = plan["items"][0]
    assert item["status"] == STATUS_DUPLICATE_CONFLICT
    assert plan["counts"]["create"] == 0


def test_parent_only_destination_is_used_when_subgenre_is_foreign_or_missing():
    plan = plan_folder_creation(
        vault_folder_id="vault",
        records=[
            {"file_id": "f1", "parent_genre": "Hardstyle"},
            {"file_id": "f2", "parent_genre": "Hardstyle", "subgenre": "Frenchcore"},
        ],
    )
    assert plan["counts"]["destinations"] == 1
    assert [i["path"] for i in plan["items"]] == ["Hardstyle"]


def test_existing_parent_and_subgenre_folders_are_a_no_op():
    plan = plan_folder_creation(
        vault_folder_id="vault",
        records=[
            {
                "file_id": "f1",
                "parent_genre": "Hardstyle",
                "subgenre": "Rawstyle",
            }
        ],
        existing_folders={
            "Hardstyle": ["hs"],
            "Hardstyle/Rawstyle": ["raw"],
        },
    )
    assert plan["counts"]["create"] == 0
    assert plan["counts"]["exists"] == 2
    assert {i["status"] for i in plan["items"]} == {STATUS_EXISTS}
