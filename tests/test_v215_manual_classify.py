"""v2.1.5 P2: unified explicit parent + subgenre classification (offline DB/fakes only)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from musicvault.core.manual_classify import (
    apply_manual_classification,
    destination_preview,
    plan_manual_classification,
    resolve_manual_columns,
)
from musicvault.core.sheet_setup import MANUAL_HEADERS
from musicvault.db import Database


class _Config:
    def __init__(self, *, subgenre_enabled: bool = False, manual_enabled: bool = False, dry_run: bool = True):
        self.subgenre_enabled = subgenre_enabled
        self.manual_enabled = manual_enabled
        self.dry_run = dry_run

    def get_bool(self, key: str, default: bool = False) -> bool:
        if key == "SUBGENRE_SYNC_APPLY_ENABLED":
            return self.subgenre_enabled
        if key == "MANUAL_CLASSIFY_APPLY_ENABLED":
            return self.manual_enabled
        return default

    def get(self, key, default=None):
        return default


def _headers():
    base = [f"Field {i}" for i in range(27)]
    base[0], base[1], base[14] = "Title", "Artist", "Drive ID"
    return base + list(MANUAL_HEADERS)


def _row(
    file_id: str,
    *,
    user_genre: str = "",
    user_subgenre: str = "",
    legacy_genre: str = "Hardcore",
    legacy_subgenre: str = "Rawstyle",
):
    row = [""] * 35
    row[0], row[1], row[14] = "Title", "Artist", file_id
    row[2], row[3] = legacy_genre, legacy_subgenre
    row[27] = user_genre
    row[31] = user_subgenre
    return row


def _record(
    file_id: str,
    *,
    parent: str = "Hardstyle",
    subgenre: str = "",
    parent_conf: str = "MEDIUM",
    sub_conf: str = "MEDIUM",
    locked_parent: str = "",
    locked_sub: str = "",
    scope_state: str = "included",
):
    return {
        "file_id": file_id,
        "name": f"Track {file_id}",
        "version": "v1",
        "scope_state": scope_state,
        "identity": {"artist": "Artist"},
        "fields": {
            "genre": {"value": parent or None, "confidence": parent_conf if parent else None},
            "subgenre": {"value": subgenre or None, "confidence": sub_conf if subgenre else None},
        },
        "user_confirmed_fields": (
            (["genre"] if locked_parent else []) + (["subgenre"] if locked_sub else [])
        ),
    }


def _plan(monkeypatch, records, rows, *, config=None):
    from musicvault.core import manual_classify

    monkeypatch.setattr(
        manual_classify, "plan_validation", lambda *a, **k: {"records": records}
    )
    unique = {str(row[14]): (index + 2, row) for index, row in enumerate(rows)}
    return plan_manual_classification(
        None,
        config or _Config(),
        headers=_headers(),
        data_rows=rows,
        unique_rows_by_id=unique,
    )


# ---------------------------------------------------------------------------------------------
# Preview semantics
# ---------------------------------------------------------------------------------------------

def test_blank_cells_mean_no_intent_and_legacy_columns_are_not_intent(monkeypatch):
    plan = _plan(
        monkeypatch,
        [_record("id-1")],
        [_row("id-1", legacy_genre="Hardcore", legacy_subgenre="Rawstyle")],
    )
    assert plan["preview_only"] is True
    assert plan["changes"] == []
    assert plan["counts"]["rows_with_intent"] == 0
    assert plan["counts"]["unchanged"] == 1


def test_explicit_pair_is_validated_atomically_and_previewed(monkeypatch):
    plan = _plan(
        monkeypatch,
        [_record("id-1", parent="Happy Hardcore")],
        [_row("id-1", user_genre="Hardstyle", user_subgenre="Rawstyle")],
    )
    assert len(plan["changes"]) == 1
    change = plan["changes"][0]
    assert change["action"] == "set_pair"
    assert change["changed_fields"] == ["genre", "subgenre"]
    assert change["new_parent"] == "Hardstyle"
    assert change["new_subgenre"] == "Rawstyle"
    assert change["destination_preview"]["path"] == "Vault/Hardstyle/Rawstyle/"
    assert change["destination_preview"]["authorizes_move"] is False


def test_parent_only_change_is_allowed_without_a_subgenre(monkeypatch):
    plan = _plan(
        monkeypatch,
        [_record("id-1", parent="Happy Hardcore")],
        [_row("id-1", user_genre="Hardcore")],
    )
    assert len(plan["changes"]) == 1
    change = plan["changes"][0]
    assert change["action"] == "set_parent"
    assert change["new_parent"] == "Hardcore"
    assert change["destination_preview"]["path"] == "Vault/Hardcore/"
    assert change["destination_preview"]["requires_move_approval"] is True


def test_parent_change_that_would_drop_an_accepted_subgenre_is_a_hold(monkeypatch):
    plan = _plan(
        monkeypatch,
        [_record("id-1", parent="Hardstyle", subgenre="Rawstyle")],
        [_row("id-1", user_genre="Hardcore")],
    )
    assert plan["changes"] == []
    assert plan["holds"][0]["action"] == "parent_change_conflicts_with_subgenre"
    assert "coordinated correction" in plan["holds"][0]["reason"]


def test_parent_change_that_would_drop_a_locked_subgenre_is_a_hold(monkeypatch):
    plan = _plan(
        monkeypatch,
        [_record("id-1", parent="Hardstyle", subgenre="Rawstyle", locked_sub="Rawstyle")],
        [_row("id-1", user_genre="Hardcore")],
    )
    assert plan["holds"][0]["action"] == "locked_subgenre_conflicts_with_parent"


def test_explicit_compatible_pair_can_correct_both_halves(monkeypatch):
    plan = _plan(
        monkeypatch,
        [_record("id-1", parent="Hardstyle", subgenre="Rawstyle", locked_sub="Rawstyle")],
        [_row("id-1", user_genre="Hardcore", user_subgenre="Frenchcore")],
    )
    assert len(plan["changes"]) == 1
    assert plan["changes"][0]["action"] == "set_pair"
    assert plan["changes"][0]["destination_preview"]["path"] == "Vault/Hardcore/Frenchcore/"


def test_unknown_taxonomy_values_are_holds(monkeypatch):
    plan = _plan(
        monkeypatch,
        [_record("id-1"), _record("id-2")],
        [
            _row("id-1", user_genre="Techno Polka"),
            _row("id-2", user_genre="Hardstyle", user_subgenre="Bedroom Rave"),
        ],
    )
    actions = {h["action"] for h in plan["holds"]}
    assert actions == {"unknown_parent_genre", "unknown_subgenre"}
    assert plan["changes"] == []


def test_incompatible_pair_is_a_hold(monkeypatch):
    plan = _plan(
        monkeypatch,
        [_record("id-1")],
        [_row("id-1", user_genre="Hardcore", user_subgenre="Rawstyle")],
    )
    assert plan["holds"][0]["action"] == "incompatible_pair"
    assert plan["holds"][0]["implied_parent"] == "Hardstyle"


def test_subgenre_only_requires_an_accepted_or_explicit_parent(monkeypatch):
    plan = _plan(
        monkeypatch,
        [_record("id-1", parent="", subgenre=""), _record("id-2", parent="Happy Hardcore")],
        [_row("id-1", user_subgenre="Rawstyle"), _row("id-2", user_subgenre="Rawstyle")],
    )
    actions = {h["action"] for h in plan["holds"]}
    assert "parent_missing" in actions
    assert "parent_mismatch" in actions


def test_duplicate_missing_and_out_of_scope_rows_are_holds(monkeypatch):
    plan = _plan(
        monkeypatch,
        [_record("id-1", scope_state="quarantined")],
        [_row("id-1", user_genre="Hardcore")],
    )
    assert plan["holds"][0]["action"] == "out_of_scope"

    unique = {"id-1": (2, _row("id-1", user_genre="Hardcore"))}
    from musicvault.core import manual_classify

    monkeypatch.setattr(
        manual_classify, "plan_validation", lambda *a, **k: {"records": [_record("id-1")]}
    )
    plan = plan_manual_classification(
        None,
        _Config(),
        headers=_headers(),
        data_rows=[_row("id-1", user_genre="Hardcore")],
        unique_rows_by_id=unique,
        duplicate_ids={"id-1": [2, 3]},
        missing_id_rows=[4],
    )
    actions = {h["action"] for h in plan["holds"]}
    assert {"duplicate_drive_id", "missing_drive_id"} <= actions


def test_destination_preview_never_authorizes_a_move():
    assert destination_preview("", "Rawstyle")["authorizes_move"] is False
    parent = destination_preview("Hardstyle")
    assert parent["path"] == "Vault/Hardstyle/"
    assert parent["authorizes_move"] is False
    assert parent["requires_move_approval"] is True


# ---------------------------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------------------------

def _pair_plan(monkeypatch):
    return _plan(
        monkeypatch,
        [_record("id-1", parent="Happy Hardcore")],
        [_row("id-1", user_genre="Hardstyle", user_subgenre="Rawstyle")],
    )


def test_apply_requires_the_exact_hash(monkeypatch, tmp_path):
    plan = _pair_plan(monkeypatch)
    db = Database(tmp_path / "mv.db")
    result = apply_manual_classification(
        db,
        _Config(subgenre_enabled=True, dry_run=False),
        plan,
        approval_hash="wrong",
        journal_path=str(tmp_path / "j.jsonl"),
        allow_writes=True,
    )
    assert result["refused"] == "approval_hash_mismatch"


def test_apply_respects_the_existing_subgenre_switch(monkeypatch, tmp_path):
    plan = _pair_plan(monkeypatch)
    db = Database(tmp_path / "mv.db")
    result = apply_manual_classification(
        db,
        _Config(subgenre_enabled=True, dry_run=True),
        plan,
        approval_hash=plan["preview_hash"],
        journal_path=str(tmp_path / "j.jsonl"),
    )
    assert result["refused"] == "apply_disabled"

    result = apply_manual_classification(
        db,
        _Config(subgenre_enabled=True, dry_run=False),
        plan,
        approval_hash=plan["preview_hash"],
        journal_path=str(tmp_path / "j.jsonl"),
    )
    assert result["applied"] is True


def test_apply_requires_a_journal(monkeypatch, tmp_path):
    plan = _pair_plan(monkeypatch)
    db = Database(tmp_path / "mv.db")
    result = apply_manual_classification(
        db,
        _Config(manual_enabled=True, dry_run=False),
        plan,
        approval_hash=plan["preview_hash"],
        journal_path="",
        allow_writes=True,
    )
    assert result["refused"] == "journal_required"


def test_apply_persists_both_fields_in_one_transaction(monkeypatch, tmp_path):
    plan = _pair_plan(monkeypatch)
    db = Database(tmp_path / "mv.db")
    journal = tmp_path / "journal.jsonl"
    result = apply_manual_classification(
        db,
        _Config(manual_enabled=True, dry_run=False),
        plan,
        approval_hash=plan["preview_hash"],
        journal_path=str(journal),
        allow_writes=True,
    )

    assert result["applied"] is True
    assert result["applied_count"] == 2
    assert result["sheet"]["state"] == "skipped_no_writer"
    with db._get_connection() as conn:
        rows = conn.execute(
            "SELECT field_name, value, level, state, reason FROM field_decisions "
            "WHERE file_id='id-1' ORDER BY field_name"
        ).fetchall()
    assert [dict(r) for r in rows] == [
        {
            "field_name": "genre",
            "value": "Hardstyle",
            "level": "USER",
            "state": "USER_LOCKED",
            "reason": "user_confirmed_sheet_genre",
        },
        {
            "field_name": "subgenre",
            "value": "Rawstyle",
            "level": "USER",
            "state": "USER_LOCKED",
            "reason": "user_confirmed_sheet_subgenre",
        },
    ]
    entries = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
    assert len(entries) == 2
    assert {e["field"] for e in entries} == {"genre", "subgenre"}
    assert all(e["content_version"] == "v1" for e in entries)
    assert all(e["approval_hash"] == plan["preview_hash"] for e in entries)


def test_reapplying_the_same_plan_updates_each_field_once(monkeypatch, tmp_path):
    plan = _pair_plan(monkeypatch)
    db = Database(tmp_path / "mv.db")
    journal = tmp_path / "journal.jsonl"
    for _ in range(2):
        apply_manual_classification(
            db,
            _Config(manual_enabled=True, dry_run=False),
            plan,
            approval_hash=plan["preview_hash"],
            journal_path=str(journal),
            allow_writes=True,
        )
    with db._get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM field_decisions").fetchone()[0] == 2


def test_apply_refuses_to_orphan_an_existing_locked_subgenre(monkeypatch, tmp_path):
    plan = _plan(
        monkeypatch,
        [_record("id-1", parent="Hardstyle")],
        [_row("id-1", user_genre="Hardcore")],
    )
    db = Database(tmp_path / "mv.db")
    with db._get_connection() as conn:
        conn.execute(
            "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES ('id-1','subgenre','Rawstyle','USER','USER_LOCKED','user_confirmed_sheet_subgenre','now')"
        )
        conn.commit()

    result = apply_manual_classification(
        db,
        _Config(manual_enabled=True, dry_run=False),
        plan,
        approval_hash=plan["preview_hash"],
        journal_path=str(tmp_path / "j.jsonl"),
        allow_writes=True,
    )
    assert result["applied"] is False
    assert result["refused"] == "user_override_conflicts"
    with db._get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM field_decisions WHERE field_name='genre'").fetchone()[0] == 0


def test_column_resolution_reports_duplicates_without_guessing():
    headers = _headers() + ["User Genre"]
    resolved = resolve_manual_columns(headers)
    assert "User Genre" in resolved["duplicates"]
    # Ambiguous duplicates are not addressable; the plan reports a hold instead of guessing.
    assert resolved["user_genre_col"] is None
