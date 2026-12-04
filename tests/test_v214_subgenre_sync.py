"""v2.1.4 P3: preview-first manual subgenre synchronisation.

All tests are offline. They prove the preview never writes, that a legacy machine tag is not user
intent, that unknown or parent-incompatible values are held rather than guessed, and that an apply
requires the exact preview digest plus a journal before persisting a USER_LOCKED decision.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from musicvault.core.rules import build_track_proposal, evaluate_hdrr_subgenre_policy
from musicvault.core.subgenre_sync import (
    PROPOSED_HEADERS,
    USER_SUBGENRE_HEADER,
    apply_subgenre_sync,
    build_sheet_cell_updates,
    build_subgenre_validation_request,
    plan_subgenre_sync,
)
from musicvault.core.progress import DisplayField
from musicvault.core.validation import field_provenance
from musicvault.db import Database

from tests.test_v213_metadata_quality import _meta, _sonovault
from tests.test_v214_hdrr_policy import _exact_artist_derived


class _Config:
    def __init__(self, *, enabled: bool = False, dry_run: bool = True):
        self._enabled = enabled
        self.dry_run = dry_run

    def get_bool(self, key: str, default: bool = False) -> bool:
        return self._enabled if key == "SUBGENRE_SYNC_APPLY_ENABLED" else default

    def get(self, key: str, default=None):
        return default


def _headers() -> list[str]:
    base = [""] * 27
    base[0], base[1] = "Title", "Artist"
    base[14] = "Drive ID"
    return base + [USER_SUBGENRE_HEADER]


def _record(
    file_id: str,
    *,
    parent: str = "Hardstyle",
    subgenre: str = "",
    hint: str = "Rawstyle",
    confirmed: bool = False,
) -> dict:
    return {
        "file_id": file_id,
        "name": f"Track {file_id}",
        "identity": {"artist": "Artist"},
        "fields": {
            "genre": {"value": parent or None},
            "subgenre": {"value": subgenre or None, "hint": hint or None},
        },
        "user_confirmed_fields": ["subgenre"] if confirmed else [],
        "hdrr_subgenre_policy": {
            "suggested_subgenre": hint,
            "suggested_parent": "Hardstyle" if hint else "",
        },
    }


def _plan(monkeypatch, records, rows, *, config=None, unique=None):
    from musicvault.core import subgenre_sync

    monkeypatch.setattr(
        subgenre_sync, "plan_validation", lambda *a, **k: {"records": records}
    )
    headers = _headers()
    data = []
    for offset, row in enumerate(rows):
        padded = list(row) + [""] * max(0, len(headers) - len(row))
        data.append(padded)
    unique_rows = unique or {
        str(row[14]): (offset + 2, row) for offset, row in enumerate(rows) if len(row) > 14
    }
    return plan_subgenre_sync(
        None,
        config or _Config(),
        headers=headers,
        data_rows=data,
        unique_rows_by_id=unique_rows,
    )


def _row(file_id: str, user_value: str = "", legacy_subgenre: str = "Hardstyle") -> list[str]:
    row = [""] * 28
    row[0], row[1] = "Title", "Artist"
    row[2] = legacy_subgenre
    row[14] = file_id
    row[27] = user_value
    return row


# ---------------------------------------------------------------------------------------------
# Preview semantics
# ---------------------------------------------------------------------------------------------

def test_preview_is_read_only_and_legacy_tag_is_not_user_intent(monkeypatch):
    plan = _plan(
        monkeypatch,
        [_record("id-1", subgenre="Hardstyle")],
        [_row("id-1", user_value="", legacy_subgenre="Rawstyle")],
    )

    assert plan["preview_only"] is True
    assert plan["changes"] == []
    assert plan["counts"]["rows_with_user_value"] == 0
    assert plan["counts"]["unchanged"] == 1


def test_suggested_subgenre_is_exposed_without_an_accepted_parent(monkeypatch):
    plan = _plan(
        monkeypatch,
        [_record("id-1", parent="", subgenre="")],
        [_row("id-1", user_value="Rawstyle")],
    )

    assert plan["holds"][0]["action"] == "parent_missing"
    assert plan["holds"][0]["suggested_subgenre"] == "Rawstyle"
    assert plan["changes"] == []


def test_parent_mismatch_is_held_not_guessed(monkeypatch):
    plan = _plan(
        monkeypatch,
        [_record("id-1", parent="Happy Hardcore", hint="Rawstyle")],
        [_row("id-1", user_value="Rawstyle")],
    )

    assert plan["holds"][0]["action"] == "parent_mismatch"
    assert plan["changes"] == []
    assert "belongs to Hardstyle" in plan["holds"][0]["reason"]


def test_unknown_value_is_held_explicitly(monkeypatch):
    plan = _plan(
        monkeypatch,
        [_record("id-1")],
        [_row("id-1", user_value="Not A Real Subgenre")],
    )

    assert plan["holds"][0]["action"] == "unknown_value"
    assert plan["changes"] == []


def test_compatible_selection_becomes_a_hash_stable_change(monkeypatch):
    plan_a = _plan(monkeypatch, [_record("id-1")], [_row("id-1", user_value="rawstyle")])
    plan_b = _plan(monkeypatch, [_record("id-1")], [_row("id-1", user_value="Rawstyle")])

    assert plan_a["changes"][0]["action"] == "set_override"
    assert plan_a["changes"][0]["new_subgenre"] == "Rawstyle"
    assert plan_a["preview_hash"] == plan_b["preview_hash"]


def test_confirming_the_current_value_is_a_change_that_locks_it(monkeypatch):
    plan = _plan(
        monkeypatch,
        [_record("id-1", subgenre="Rawstyle")],
        [_row("id-1", user_value="Rawstyle")],
    )

    assert plan["changes"][0]["action"] == "confirm_current"


def test_already_locked_rows_are_idempotent(monkeypatch):
    plan = _plan(
        monkeypatch,
        [_record("id-1", subgenre="Rawstyle", confirmed=True)],
        [_row("id-1", user_value="Rawstyle")],
    )

    assert plan["changes"] == []
    assert plan["counts"]["unchanged"] == 1


def test_missing_additive_column_is_reported_without_writing(monkeypatch):
    from musicvault.core import subgenre_sync

    monkeypatch.setattr(subgenre_sync, "plan_validation", lambda *a, **k: {"records": []})
    headers = [""] * 27
    headers[14] = "Drive ID"
    plan = plan_subgenre_sync(
        None,
        _Config(),
        headers=headers,
        data_rows=[["id-1"]],
        unique_rows_by_id={"id-1": (2, ["id-1"])},
    )

    assert USER_SUBGENRE_HEADER in plan["proposed_headers_missing"]
    assert set(plan["proposed_headers_missing"]) == set(PROPOSED_HEADERS)
    assert plan["changes"] == []


# ---------------------------------------------------------------------------------------------
# Apply gates
# ---------------------------------------------------------------------------------------------

def _apply_plan(monkeypatch) -> dict:
    return _plan(monkeypatch, [_record("id-1")], [_row("id-1", user_value="Rawstyle")])


def test_apply_refuses_a_wrong_hash(monkeypatch, tmp_path):
    plan = _apply_plan(monkeypatch)
    db = Database(tmp_path / "mv.db")

    result = apply_subgenre_sync(
        db,
        _Config(enabled=True, dry_run=False),
        plan,
        approval_hash="wrong",
        journal_path=str(tmp_path / "journal.jsonl"),
        allow_writes=False,
    )

    assert result["applied"] is False
    assert result["refused"] == "approval_hash_mismatch"
    with db._get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM field_decisions").fetchone()[0] == 0


def test_apply_refuses_when_disabled_even_with_the_right_hash(monkeypatch, tmp_path):
    plan = _apply_plan(monkeypatch)
    db = Database(tmp_path / "mv.db")

    result = apply_subgenre_sync(
        db,
        _Config(enabled=False, dry_run=False),
        plan,
        approval_hash=plan["preview_hash"],
        journal_path=str(tmp_path / "journal.jsonl"),
        allow_writes=False,
    )

    assert result["applied"] is False
    assert result["refused"] == "apply_disabled"


def test_apply_requires_a_journal(monkeypatch, tmp_path):
    plan = _apply_plan(monkeypatch)
    db = Database(tmp_path / "mv.db")

    result = apply_subgenre_sync(
        db,
        _Config(enabled=True, dry_run=False),
        plan,
        approval_hash=plan["preview_hash"],
        journal_path="",
        allow_writes=True,
    )

    assert result["applied"] is False
    assert result["refused"] == "journal_required"


def test_apply_persists_a_user_locked_decision_and_a_journal_entry(monkeypatch, tmp_path):
    plan = _apply_plan(monkeypatch)
    db = Database(tmp_path / "mv.db")
    journal = tmp_path / "journal.jsonl"

    result = apply_subgenre_sync(
        db,
        _Config(enabled=True, dry_run=False),
        plan,
        approval_hash=plan["preview_hash"],
        journal_path=str(journal),
        allow_writes=True,
    )

    assert result["applied"] is True
    assert result["applied_count"] == 1
    assert result["sheet"]["state"] == "skipped_no_writer"
    with db._get_connection() as conn:
        row = conn.execute(
            "SELECT value, level, state, reason FROM field_decisions WHERE file_id='id-1'"
        ).fetchone()
    assert dict(row) == {
        "value": "Rawstyle",
        "level": "USER",
        "state": "USER_LOCKED",
        "reason": "user_confirmed_sheet_subgenre",
    }
    entry = json.loads(journal.read_text(encoding="utf-8").strip())
    assert entry["before"] is None
    assert entry["after"]["value"] == "Rawstyle"
    assert entry["approval_hash"] == plan["preview_hash"]


def test_reapplying_the_same_plan_updates_one_row_only(monkeypatch, tmp_path):
    plan = _apply_plan(monkeypatch)
    db = Database(tmp_path / "mv.db")
    journal = tmp_path / "journal.jsonl"

    for _ in range(2):
        apply_subgenre_sync(
            db,
            _Config(enabled=True, dry_run=False),
            plan,
            approval_hash=plan["preview_hash"],
            journal_path=str(journal),
            allow_writes=True,
        )

    with db._get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM field_decisions").fetchone()[0] == 1
    assert len(journal.read_text(encoding="utf-8").strip().splitlines()) == 2


# ---------------------------------------------------------------------------------------------
# A user lock supersedes automatic suggestions
# ---------------------------------------------------------------------------------------------

def test_user_lock_wins_with_manual_provenance_not_provider_confidence():
    proposal = build_track_proposal(
        _meta("Artist", "Track", 150.0),
        [_sonovault("Track", ["Artist"], 150.0, ["Hardstyle"])],
        artist_rules=[],
        user_overrides={"subgenre": "Rawstyle"},
    )

    assert proposal["subgenre"] == "Rawstyle"
    assert proposal["field_evidence"]["subgenre"]["confidence"] == "MEDIUM"
    assert "user confirmed" in proposal["field_evidence"]["subgenre"]["decision_reason"]
    assert proposal["user_confirmed_fields"] == ["subgenre"]
    assert "subgenre" in proposal["artist_rule_override_fields"]

    item = DisplayField(
        field="subgenre",
        value="Rawstyle",
        confidence="MEDIUM",
        state="accepted",
        reason=proposal["field_evidence"]["subgenre"]["decision_reason"],
    )
    assert field_provenance("subgenre", item, research_done=True) == "user_confirmed"


def test_a_parent_incompatible_lock_is_refused_with_a_reason():
    proposal = build_track_proposal(
        _meta("Artist", "Track", 150.0),
        [_sonovault("Track", ["Artist"], 150.0, ["Happy Hardcore"])],
        artist_rules=[],
        user_overrides={"subgenre": "Rawstyle"},
    )

    assert proposal["subgenre"] != "Rawstyle"
    assert proposal["user_override_conflicts"]
    assert "not accepted parent" in proposal["user_override_conflicts"][0]


def test_hdrr_suggestion_is_visible_even_without_a_parent():
    policy = evaluate_hdrr_subgenre_policy(
        meta=_meta("Artist", "Drop That Low", 150.0),
        candidates=[_exact_artist_derived("Rawstyle")],
        parent_genre="",
        proposed_subgenre="",
    )

    assert policy["selected"] is False
    assert policy["suggested_subgenre"] == "Rawstyle"
    assert policy["suggested_parent"] == "Hardstyle"
    assert "no accepted parent" in policy["reason"]


def test_dropdown_template_is_flat_and_documents_the_dependency_limit():
    request = build_subgenre_validation_request(sheet_id=0, column_index=27)

    rule = request["requests"][0]["setDataValidation"]["rule"]
    assert rule["condition"]["type"] == "ONE_OF_LIST"
    assert {"userEnteredValue": "Rawstyle"} in rule["condition"]["values"]
    assert "no native dependent-dropdown" in request["limitation"]


def test_sheet_updates_target_only_the_user_column(monkeypatch):
    plan = _plan(
        monkeypatch,
        [_record("id-1"), _record("id-2", parent="")],
        [_row("id-1", user_value="Rawstyle"), _row("id-2", user_value="Rawstyle")],
    )

    updates = build_sheet_cell_updates(plan)
    assert updates == [
        {"range": "'Tracks'!AB2", "value": "Rawstyle", "file_id": "id-1"}
    ]
