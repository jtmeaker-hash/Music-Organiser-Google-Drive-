"""v2.2.2 P0: permanent manual subgenre confirmation (offline DB only)."""
from __future__ import annotations

import json

import pytest

from musicvault.core.genre import (
    SUBGENRE_PARENT,
    canonical_subgenre,
    is_subgenre_placeholder,
    subgenre_review_marker,
)
from musicvault.core.manual_classify import (
    SUBGENRE_CONFIRMED_REASON,
    apply_manual_subgenre_confirmation,
    plan_manual_classification,
    plan_manual_subgenre_confirmation,
)
from musicvault.core.sheet_setup import MANUAL_HEADERS
from musicvault.db import Database


class _Config:
    def __init__(self, *, enabled: bool = False, dry_run: bool = True):
        self.enabled = enabled
        self.dry_run = dry_run

    def get_bool(self, key: str, default: bool = False) -> bool:
        if key in ("SUBGENRE_SYNC_APPLY_ENABLED", "MANUAL_CLASSIFY_APPLY_ENABLED"):
            return self.enabled
        return default

    def get(self, key, default=None):
        return default


def _db(tmp_path) -> Database:
    return Database(tmp_path / "musicvault.db")


def _decide(
    db: Database,
    file_id: str,
    field: str,
    value: str,
    *,
    level: str = "USER",
    state: str = "USER_LOCKED",
) -> None:
    with db._get_connection() as conn:
        conn.execute(
            "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES (?, ?, ?, ?, ?, 'fixture', '2026-01-01T00:00:00Z') "
            "ON CONFLICT(file_id, field_name) DO UPDATE SET value=excluded.value, "
            "level=excluded.level, state=excluded.state, reason=excluded.reason",
            (file_id, field, value, level, state),
        )
        conn.commit()


def _rows(db: Database, file_id: str):
    with db._get_connection() as conn:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT field_name, value, level, state, reason FROM field_decisions "
                "WHERE file_id=? ORDER BY field_name",
                (file_id,),
            ).fetchall()
        ]


def test_frenchtempo_hybrid_is_configured_and_review_suffix_is_not_taxonomy():
    assert SUBGENRE_PARENT["Frenchtempo / Hybrid"] == "Hardcore"
    assert canonical_subgenre("Frenchtempo / Hybrid") == "Frenchtempo / Hybrid"
    assert canonical_subgenre("frenchtempo / hybrid") == "Frenchtempo / Hybrid"
    assert canonical_subgenre("Frenchtempo / Hybrid (review)") == "Frenchtempo / Hybrid"
    assert canonical_subgenre("  Frenchtempo / Hybrid   (REVIEW) ") == "Frenchtempo / Hybrid"
    assert subgenre_review_marker("Frenchtempo / Hybrid (review)") is True
    assert subgenre_review_marker("Frenchtempo / Hybrid") is False
    # A configured value with the legacy marker is review state, never "Subgenre Pending".
    assert is_subgenre_placeholder("Frenchtempo / Hybrid (review)") is False
    assert is_subgenre_placeholder("Subgenre Pending") is True


def test_production_hyperverb_acceptance_cases_use_the_general_workflow(tmp_path):
    """The two operator-rejected proposals are acceptance cases, not resolver special cases."""
    production_ids = (
        "1h0r1eoq6ZwIwy2XrWShp_2XxyLLRMwL_",
        "17Ft4IlpkB5bkjfLwLL-bD5rC511rthuc",
    )
    db = _db(tmp_path)
    for fid in production_ids:
        _decide(db, fid, "genre", "Hardcore", level="HIGH", state="HIGH_LOCKED")
    plan = plan_manual_subgenre_confirmation(
        db, [(fid, "Frenchtempo / Hybrid (review)") for fid in production_ids]
    )
    result = apply_manual_subgenre_confirmation(
        db,
        _Config(enabled=True, dry_run=False),
        plan,
        approval_hash=plan["preview_hash"],
        journal_path=str(tmp_path / "production_acceptance.jsonl"),
    )
    assert result["applied"] is True
    assert result["applied_count"] == 2
    for fid in production_ids:
        rows = {row["field_name"]: row for row in _rows(db, fid)}
        assert rows["genre"]["value"] == "Hardcore"
        assert rows["genre"]["state"] == "HIGH_LOCKED"
        assert rows["subgenre"]["value"] == "Frenchtempo / Hybrid"
        assert rows["subgenre"]["state"] == "USER_LOCKED"
        assert rows["subgenre"]["reason"] == SUBGENRE_CONFIRMED_REASON


def test_preview_accepts_two_confirmed_hybrids_and_keeps_review_marker(tmp_path):
    db = _db(tmp_path)
    for fid in ("id-hyperverb", "id-dream"):
        _decide(db, fid, "genre", "Hardcore", level="HIGH", state="HIGH_LOCKED")

    plan = plan_manual_subgenre_confirmation(
        db,
        [
            ("id-hyperverb", "Frenchtempo / Hybrid (review)"),
            {"file_id": "id-dream", "subgenre": "Frenchtempo / Hybrid (review)"},
        ],
    )

    assert plan["mode"] == "manual_subgenre_confirmation"
    assert plan["preview_only"] is True
    assert plan["counts"]["changes"] == 2
    assert plan["counts"]["review_markers"] == 2
    assert plan["preview_hash"]
    assert {c["subgenre"] for c in plan["changes"]} == {"Frenchtempo / Hybrid"}
    assert {c["accepted_parent"] for c in plan["changes"]} == {"Hardcore"}
    assert all(c["review_marker"] is True for c in plan["changes"])
    # Preview is pure.
    assert _rows(db, "id-hyperverb") == [
        {
            "field_name": "genre",
            "value": "Hardcore",
            "level": "HIGH",
            "state": "HIGH_LOCKED",
            "reason": "fixture",
        }
    ]


def test_apply_locks_only_subgenre_and_leaves_genre_untouched(tmp_path):
    db = _db(tmp_path)
    _decide(db, "id-a", "genre", "Hardcore", level="HIGH", state="HIGH_LOCKED")
    _decide(db, "id-b", "genre", "Hardcore", level="USER", state="USER_LOCKED")
    plan = plan_manual_subgenre_confirmation(
        db,
        [
            ("id-a", "Frenchtempo / Hybrid (review)"),
            ("id-b", "Frenchtempo / Hybrid (review)"),
        ],
    )
    journal = tmp_path / "manual_subgenre.jsonl"

    result = apply_manual_subgenre_confirmation(
        db,
        _Config(enabled=True, dry_run=False),
        plan,
        approval_hash=plan["preview_hash"],
        journal_path=str(journal),
    )

    assert result["applied"] is True
    assert result["applied_count"] == 2
    assert result["sheet"]["state"] == "skipped_no_writer"
    for fid, parent_level, parent_state in (
        ("id-a", "HIGH", "HIGH_LOCKED"),
        ("id-b", "USER", "USER_LOCKED"),
    ):
        rows = _rows(db, fid)
        assert [r["field_name"] for r in rows] == ["genre", "subgenre"]
        assert rows[0]["value"] == "Hardcore"
        assert rows[0]["level"] == parent_level
        assert rows[0]["state"] == parent_state
        assert rows[1] == {
            "field_name": "subgenre",
            "value": "Frenchtempo / Hybrid",
            "level": "USER",
            "state": "USER_LOCKED",
            "reason": SUBGENRE_CONFIRMED_REASON,
        }
    entries = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
    assert len(entries) == 2
    assert {e["field"] for e in entries} == {"subgenre"}
    assert {e["after"]["value"] for e in entries} == {"Frenchtempo / Hybrid"}
    assert all(e["approval_hash"] == plan["preview_hash"] for e in entries)


def test_confirmation_overrides_automated_subgenre_but_not_parent(tmp_path):
    db = _db(tmp_path)
    _decide(db, "id-a", "genre", "Hardcore", level="HIGH", state="HIGH_LOCKED")
    _decide(
        db,
        "id-a",
        "subgenre",
        "Mainstream Hardcore",
        level="MEDIUM",
        state="MEDIUM_PROVISIONAL",
    )
    plan = plan_manual_subgenre_confirmation(
        db, [("id-a", "Frenchtempo / Hybrid (review)")]
    )
    assert plan["changes"][0]["previous_subgenre"] == "Mainstream Hardcore"
    assert plan["changes"][0]["previous_subgenre_state"] == "MEDIUM_PROVISIONAL"

    result = apply_manual_subgenre_confirmation(
        db,
        _Config(enabled=True, dry_run=False),
        plan,
        approval_hash=plan["preview_hash"],
        journal_path=str(tmp_path / "j.jsonl"),
    )
    assert result["applied"] is True
    rows = {r["field_name"]: r for r in _rows(db, "id-a")}
    assert rows["genre"]["value"] == "Hardcore"
    assert rows["genre"]["state"] == "HIGH_LOCKED"
    assert rows["subgenre"]["value"] == "Frenchtempo / Hybrid"
    assert rows["subgenre"]["state"] == "USER_LOCKED"
    assert rows["subgenre"]["reason"] == SUBGENRE_CONFIRMED_REASON


def test_second_preview_and_apply_are_idempotent(tmp_path):
    db = _db(tmp_path)
    _decide(db, "id-a", "genre", "Hardcore")
    plan = plan_manual_subgenre_confirmation(db, [("id-a", "Frenchtempo / Hybrid")])
    cfg = _Config(enabled=True, dry_run=False)
    first = apply_manual_subgenre_confirmation(
        db,
        cfg,
        plan,
        approval_hash=plan["preview_hash"],
        journal_path=str(tmp_path / "j.jsonl"),
    )
    assert first["applied_count"] == 1

    second_plan = plan_manual_subgenre_confirmation(db, [("id-a", "Frenchtempo / Hybrid")])
    assert second_plan["changes"] == []
    assert second_plan["holds"][0]["reason"] == "already_confirmed"

    # Even a replayed original plan is safe: the identical lock is skipped, not rewritten.
    replay = apply_manual_subgenre_confirmation(
        db,
        cfg,
        plan,
        approval_hash=plan["preview_hash"],
        journal_path=str(tmp_path / "j.jsonl"),
    )
    assert replay["applied"] is True
    assert replay["applied_count"] == 0
    assert replay["skipped_count"] == 1
    assert len(_rows(db, "id-a")) == 2


def test_digest_mismatch_writes_nothing(tmp_path):
    db = _db(tmp_path)
    _decide(db, "id-a", "genre", "Hardcore")
    plan = plan_manual_subgenre_confirmation(db, [("id-a", "Frenchtempo / Hybrid")])
    result = apply_manual_subgenre_confirmation(
        db,
        _Config(enabled=True, dry_run=False),
        plan,
        approval_hash="not-the-digest",
        journal_path=str(tmp_path / "j.jsonl"),
    )
    assert result["applied"] is False
    assert result["refused"] == "approval_hash_mismatch"
    assert [r["field_name"] for r in _rows(db, "id-a")] == ["genre"]


def test_requires_apply_gate_and_journal(tmp_path):
    db = _db(tmp_path)
    _decide(db, "id-a", "genre", "Hardcore")
    plan = plan_manual_subgenre_confirmation(db, [("id-a", "Frenchtempo / Hybrid")])

    disabled = apply_manual_subgenre_confirmation(
        db,
        _Config(enabled=False, dry_run=False),
        plan,
        approval_hash=plan["preview_hash"],
        journal_path=str(tmp_path / "j.jsonl"),
    )
    assert disabled["refused"] == "apply_disabled"

    no_journal = apply_manual_subgenre_confirmation(
        db,
        _Config(enabled=True, dry_run=False),
        plan,
        approval_hash=plan["preview_hash"],
        journal_path="",
    )
    assert no_journal["refused"] == "journal_required"
    assert [r["field_name"] for r in _rows(db, "id-a")] == ["genre"]


def test_incompatible_parent_is_held_not_invented(tmp_path):
    db = _db(tmp_path)
    _decide(db, "id-a", "genre", "Hardstyle")
    plan = plan_manual_subgenre_confirmation(db, [("id-a", "Frenchtempo / Hybrid (review)")])

    assert plan["changes"] == []
    assert plan["holds"][0]["reason"] == "parent_mismatch"
    assert plan["holds"][0]["accepted_parent"] == "Hardstyle"
    assert plan["holds"][0]["implied_parent"] == "Hardcore"
    assert [r["field_name"] for r in _rows(db, "id-a")] == ["genre"]


def test_missing_parent_and_unknown_subgenre_are_actionable_holds(tmp_path):
    db = _db(tmp_path)
    no_parent = plan_manual_subgenre_confirmation(db, [("id-a", "Frenchtempo / Hybrid")])
    assert no_parent["changes"] == []
    assert no_parent["holds"][0]["reason"] == "parent_missing"

    _decide(db, "id-b", "genre", "Hardcore")
    unknown = plan_manual_subgenre_confirmation(db, [("id-b", "Not A Configured Style")])
    assert unknown["changes"] == []
    assert unknown["holds"][0]["reason"] == "unknown_subgenre"


def test_sheet_plan_accepts_hybrid_and_blank_cells_never_replace_a_lock(monkeypatch):
    from musicvault.core import manual_classify as module

    base = [f"Field {i}" for i in range(27)]
    base[0], base[1], base[14] = "Title", "Artist", "Drive ID"
    headers = base + list(MANUAL_HEADERS)
    row = [""] * (27 + len(MANUAL_HEADERS))
    row[0], row[1], row[14] = "Track", "Artist", "id-a"
    sub_col = headers.index("User Subgenre")
    row[sub_col] = "Frenchtempo / Hybrid (review)"
    record = {
        "file_id": "id-a",
        "name": "Track",
        "version": "v1",
        "scope_state": "included",
        "identity": {"artist": "Artist"},
        "fields": {
            "genre": {"value": "Hardcore", "confidence": "MEDIUM"},
            "subgenre": {"value": "Mainstream Hardcore", "confidence": "MEDIUM"},
        },
        "user_confirmed_fields": [],
    }
    monkeypatch.setattr(module, "plan_validation", lambda *a, **k: {"records": [record]})
    plan = plan_manual_classification(
        None,
        None,
        headers=headers,
        data_rows=[row],
        unique_rows_by_id={"id-a": (2, row)},
    )
    assert len(plan["changes"]) == 1
    assert plan["changes"][0]["action"] == "set_subgenre"
    assert plan["changes"][0]["new_subgenre"] == "Frenchtempo / Hybrid"
    assert plan["changes"][0]["new_parent"] == "Hardcore"

    # A durable user confirmation is already present and the Sheet intent is blank: the automated
    # "Mainstream Hardcore" value is never turned into a change.
    row[sub_col] = ""
    locked_record = dict(record)
    locked_record["user_confirmed_fields"] = ["subgenre"]
    locked_record["fields"] = {
        "genre": {"value": "Hardcore", "confidence": "MEDIUM"},
        "subgenre": {"value": "Frenchtempo / Hybrid", "confidence": "HIGH"},
    }
    monkeypatch.setattr(
        module, "plan_validation", lambda *a, **k: {"records": [locked_record]}
    )
    locked_plan = plan_manual_classification(
        None,
        None,
        headers=headers,
        data_rows=[row],
        unique_rows_by_id={"id-a": (2, row)},
    )
    assert locked_plan["changes"] == []


def test_duplicate_ids_are_held_and_explicit_parent_is_validated(tmp_path):
    db = _db(tmp_path)
    duplicate = plan_manual_subgenre_confirmation(
        db,
        [("id-a", "Frenchtempo / Hybrid"), ("id-a", "Frenchtempo / Hybrid")],
    )
    assert duplicate["changes"] == []
    assert "duplicate_file_id" in {h["reason"] for h in duplicate["holds"]}

    explicit = plan_manual_subgenre_confirmation(
        db,
        [{"file_id": "id-a", "subgenre": "Frenchtempo / Hybrid", "accepted_parent": "Hardcore"}],
    )
    assert explicit["counts"]["changes"] == 1
    assert explicit["changes"][0]["accepted_parent"] == "Hardcore"

    wrong = plan_manual_subgenre_confirmation(
        db,
        [{"file_id": "id-a", "subgenre": "Frenchtempo / Hybrid", "accepted_parent": "Hardstyle"}],
    )
    assert wrong["changes"] == []
    assert wrong["holds"][0]["reason"] == "parent_mismatch"
