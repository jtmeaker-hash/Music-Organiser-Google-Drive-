"""v2.1.6 P1B: preview + gated bounded machine suggestion sync (offline fakes only).

Every test runs against an isolated temporary database, a fake Sheets service and stored catalogue
candidates. No provider, Drive, Sheet or audio call is made.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from musicvault.config import Config
from musicvault.core.genre import SUBGENRE_PARENT
from musicvault.core.suggestion_sync import (
    GENRE_HEADER,
    GENRE_SOURCE_HEADER,
    GENRE_STATE_HEADER,
    SUB_HEADER,
    SUB_SOURCE_HEADER,
    SUB_STATE_HEADER,
    SUGGESTION_HEADERS,
    apply_suggestions,
    plan_suggestions,
)
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata

BASE_HEADERS = [""] * 27
BASE_HEADERS[0] = "Title"
BASE_HEADERS[1] = "Artist"
BASE_HEADERS[14] = "Drive ID"

HEADERS = BASE_HEADERS + [GENRE_HEADER, GENRE_SOURCE_HEADER, GENRE_STATE_HEADER,
                          SUB_HEADER, SUB_SOURCE_HEADER, SUB_STATE_HEADER]
COL = {name: 27 + i for i, name in enumerate(SUGGESTION_HEADERS)}
FIRST, LAST = COL[GENRE_HEADER], COL[SUB_STATE_HEADER]


class _Resp:
    def __init__(self, status: int):
        self.status = status


class _HttpError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        if status is not None:
            self.resp = _Resp(status)


class _FakeSheets:
    """Minimal Sheets surface with real ranges, FORMULA rendering and write failure modes."""

    def __init__(self, rows, headers=None):
        self.headers = list(headers or HEADERS)
        self.rows = [list(r) + [""] * (len(self.headers) - len(r)) for r in rows]
        self.writes: list[dict] = []
        self.write_error: _HttpError | None = None
        self.corrupt_writes = False
        self.fail_read = False

    # -- reads -------------------------------------------------------------------------------
    def fetch_header_row(self, spreadsheet_id, range_name="Tracks!1:1"):
        return list(self.headers)

    def fetch_master_rows(self, spreadsheet_id, range_name="Tracks!A2:AA"):
        return [list(r) for r in self.rows]

    def _slice(self, range_name):
        match = re.search(r"!([A-Z]+)(\d+):([A-Z]*)(\d*)$", range_name)
        if not match:
            raise AssertionError(f"unexpected range {range_name!r}")
        start_col, start_row, end_col, end_row = match.groups()
        row_num = int(start_row)

        def letters_to_index(letters):
            value = 0
            for ch in letters:
                value = value * 26 + (ord(ch) - 64)
            return value - 1

        lo = letters_to_index(start_col)
        hi = letters_to_index(end_col) if end_col else len(self.headers) - 1
        return row_num, lo, hi

    def read_values(self, spreadsheet_id, range_name, value_render_option=None):
        if self.fail_read:
            raise _HttpError("read failed")
        row_num, lo, hi = self._slice(range_name)
        index = 1 if row_num == 1 else row_num - 2
        if index < 0 or index >= len(self.rows):
            return []
        row = self.rows[index]
        return [row[lo:hi + 1]]

    # -- writes ------------------------------------------------------------------------------
    def batch_write_values_raw(self, spreadsheet_id, data):
        if self.write_error is not None:
            raise self.write_error
        updated = 0
        for item in data:
            match = re.search(r"!([A-Z]+)(\d+)$", item["range"])
            assert match, item["range"]
            letters, row_text = match.groups()
            col = 0
            for ch in letters:
                col = col * 26 + (ord(ch) - 64)
            col -= 1
            row_index = int(row_text) - 2
            value = item["values"][0][0]
            if self.corrupt_writes:
                value = f"{value}!"
            self.rows[row_index][col] = value
            self.writes.append({"range": item["range"], "value": value})
            updated += 1
        return {"updatedCells": updated}


class _GateConfig:
    def __init__(self, *, enabled: bool = True, dry_run: bool = False, sheet_id: str = "SHEET123"):
        self._enabled = enabled
        self.dry_run = dry_run
        self.sheet_id = sheet_id

    def get_bool(self, key, default=False):
        if key == "SUGGESTION_SYNC_APPLY_ENABLED":
            return self._enabled
        return default

    def get(self, key, default=None):
        return default


def _track(db: Database, file_id: str, *, artist="Da Tweekaz", title="Escape", version="v1") -> Track:
    track = Track(
        file_id,
        f"{file_id}.flac",
        is_live_source=True,
        metadata=TrackMetadata(
            version=version, artist=artist, title=title, identity_confidence="verified_embedded"
        ),
    )
    db.save_track(track)
    return track


def _sonovault(parent: str, *, subgenre: str = "", verification="Duration supported") -> Candidate:
    return Candidate(
        provider="SonoVault",
        title="Escape",
        artists=["Da Tweekaz"],
        duration=182.0,
        genre=[parent] + ([subgenre] if subgenre else []),
        verification=verification,
        match_confidence="exact",
        source_family="sonovault",
    )


def _store(db: Database, file_id: str, candidates, version="v1"):
    db.update_research_result(
        file_id,
        "success",
        version,
        candidates=candidates,
        provider_calls={"_meta": {"lookup_complete": True}},
    )


def _row(file_id: str, *, genre="", genre_source="", genre_state="", sub="", sub_source="", sub_state=""):
    row = [""] * len(HEADERS)
    row[0], row[1], row[14] = "Escape", "Da Tweekaz", file_id
    row[COL[GENRE_HEADER]] = genre
    row[COL[GENRE_SOURCE_HEADER]] = genre_source
    row[COL[GENRE_STATE_HEADER]] = genre_state
    row[COL[SUB_HEADER]] = sub
    row[COL[SUB_SOURCE_HEADER]] = sub_source
    row[COL[SUB_STATE_HEADER]] = sub_state
    return row


@pytest.fixture
def config(monkeypatch):
    monkeypatch.setenv("SHEET_ID", "SHEET123")
    monkeypatch.setenv("SOURCE_FOLDER_ID", "SRC")
    monkeypatch.setenv("VAULT_FOLDER_ID", "VLT")
    return Config()


def _trusted_fixture(db: Database):
    _track(db, "FILE_1")
    _store(db, "FILE_1", [_sonovault("Hardstyle")])


def test_trusted_single_source_parent_is_a_suggestion_not_a_confirmation(tmp_path, config):
    db = Database(tmp_path / "library.db")
    _trusted_fixture(db)
    sheets = _FakeSheets([_row("FILE_1")])

    plan = plan_suggestions(db, config, sheets)

    assert plan["preview_only"] is True
    assert plan["missing_headers"] == []
    row = plan["rows"][0]
    assert row["suggested_genre"] == "Hardstyle"
    assert row["genre_source"] == "recording_verified:sonovault"
    assert row["genre_sync_state"] == "suggested"
    assert row["suggested_subgenre"] == ""
    assert row["subgenre_sync_state"] in ("pending", "unavailable")
    assert row["action"] == "update"
    assert sheets.writes == []  # preview never writes


def test_user_columns_and_unowned_cells_are_never_planned(tmp_path, config):
    db = Database(tmp_path / "library.db")
    _trusted_fixture(db)
    sheets = _FakeSheets([_row("FILE_1")])

    plan = plan_suggestions(db, config, sheets)
    touched = {int(cell["col_index_0"]) for row in plan["rows"] for cell in row["cells"]}
    assert touched <= {COL[name] for name in SUGGESTION_HEADERS}
    assert 2 not in touched and 3 not in touched  # legacy Genre/Subgenre
    assert all(27 <= index <= 32 for index in touched)


def test_a_target_formula_is_a_hold_and_is_not_overwritten(tmp_path, config):
    db = Database(tmp_path / "library.db")
    _trusted_fixture(db)
    row = _row("FILE_1")
    row[COL[GENRE_HEADER]] = "=UPPER(A2)"
    sheets = _FakeSheets([row])

    plan = plan_suggestions(db, config, sheets)

    assert plan["rows"][0]["action"] == "held_formula"
    assert any(h["action"] == "target_has_formula" for h in plan["holds"])
    assert plan["rows"][0]["cells"] == []


def test_duplicate_and_missing_drive_ids_are_holds(tmp_path, config):
    db = Database(tmp_path / "library.db")
    _trusted_fixture(db)
    sheets = _FakeSheets([_row("FILE_1"), _row("FILE_1"), _row("")])

    plan = plan_suggestions(db, config, sheets)
    actions = {h["action"] for h in plan["holds"]}

    assert "duplicate_drive_id" in actions
    assert "missing_drive_id" in actions
    assert plan["rows"] == []  # an ambiguous ID is never selected


def test_untrusted_evidence_stays_a_pending_hint_not_a_value(tmp_path, config):
    db = Database(tmp_path / "library.db")
    _track(db, "FILE_1")
    artist_only = Candidate(
        provider="HDRR",
        title="Escape",
        artists=["Da Tweekaz"],
        genre=["Hardstyle"],
        verification="Duration supported",
        match_confidence="exact",
        source_family="hdrr",
        genre_evidence_kind="artist_derived",
    )
    _store(db, "FILE_1", [artist_only])
    sheets = _FakeSheets([_row("FILE_1")])

    plan = plan_suggestions(db, config, sheets)
    row = plan["rows"][0]

    assert row["suggested_genre"] == ""
    assert row["genre_sync_state"] in ("pending", "unavailable")
    assert row["genre_source"] in ("suggestion_only:Hardstyle", "unavailable", "pending_research")


def test_conflicting_parent_evidence_is_reported_as_a_conflict(tmp_path, config):
    db = Database(tmp_path / "library.db")
    _track(db, "FILE_1")
    _store(
        db,
        "FILE_1",
        [_sonovault("Hardstyle"), _sonovault("Hardcore")],
    )
    sheets = _FakeSheets([_row("FILE_1")])

    plan = plan_suggestions(db, config, sheets)
    row = plan["rows"][0]

    assert row["suggested_genre"] == ""
    assert row["genre_sync_state"] == "conflict"
    assert row["genre_source"] == "conflict"


def test_existing_machine_suggestion_is_retained_and_marked_held(tmp_path, config):
    db = Database(tmp_path / "library.db")
    _track(db, "FILE_1")  # research pending, no candidates
    sheets = _FakeSheets([_row("FILE_1", genre="Techno", genre_source="recording_verified", genre_state="suggested")])

    plan = plan_suggestions(db, config, sheets)
    row = plan["rows"][0]

    assert row["suggested_genre"] == "Techno"  # never blanked on an evidence outage
    assert row["retained"] == {GENRE_HEADER: "Techno"}
    assert row["genre_sync_state"] == "held"
    assert row["genre_source"] == "retained_previous_suggestion"


def test_user_lock_is_reported_as_confirmed_without_being_a_machine_guess(tmp_path, config):
    db = Database(tmp_path / "library.db")
    _trusted_fixture(db)
    with db._get_connection() as conn:
        conn.execute(
            "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES ('FILE_1', 'genre', 'Hardcore', 'USER', 'USER_LOCKED', 'user_confirmed', '2026-01-01T00:00:00Z')"
        )
        conn.commit()
    sheets = _FakeSheets([_row("FILE_1")])

    plan = plan_suggestions(db, config, sheets)
    row = plan["rows"][0]

    assert row["suggested_genre"] == "Hardcore"
    assert row["genre_source"] == "user_confirmed"
    assert row["genre_sync_state"] == "confirmed"


def test_apply_requires_gate_hash_and_journal(tmp_path, config):
    db = Database(tmp_path / "library.db")
    _trusted_fixture(db)
    sheets = _FakeSheets([_row("FILE_1")])
    plan = plan_suggestions(db, config, sheets)
    journal = tmp_path / "journal.jsonl"

    disabled = apply_suggestions(
        _GateConfig(enabled=False), db, sheets, plan, plan["preview_hash"], str(journal)
    )
    assert disabled["applied"] is False and disabled["refused"] == "apply_disabled"

    dry = apply_suggestions(
        _GateConfig(enabled=True, dry_run=True), db, sheets, plan, plan["preview_hash"], str(journal)
    )
    assert dry["refused"] == "apply_disabled"

    bad_hash = apply_suggestions(
        _GateConfig(), db, sheets, plan, "0" * 64, str(journal)
    )
    assert bad_hash["refused"] == "approval_hash_mismatch"

    no_journal = apply_suggestions(_GateConfig(), db, sheets, plan, plan["preview_hash"], None)
    assert no_journal["refused"] == "journal_required"
    assert sheets.writes == []


def test_apply_writes_only_changed_cells_and_verifies_them(tmp_path, config):
    db = Database(tmp_path / "library.db")
    _trusted_fixture(db)
    sheets = _FakeSheets([_row("FILE_1")])
    plan = plan_suggestions(db, config, sheets)
    journal = tmp_path / "journal.jsonl"

    result = apply_suggestions(_GateConfig(), db, sheets, plan, plan["preview_hash"], str(journal))

    assert result["applied"] is True
    assert result["status"] == "applied_verified"
    assert result["writes"] == len(sheets.writes) >= 2
    written_ranges = {w["range"] for w in sheets.writes}
    assert f"'Tracks'!AB2" in written_ranges  # Suggested Genre
    # User / legacy cells keep their original (blank) values.
    assert sheets.rows[0][2] == "" and sheets.rows[0][3] == ""
    events = [json.loads(line)["event"] for line in journal.read_text().splitlines()]
    assert events[0] == "apply_intended"
    assert events[-1] == "apply_observed"

    second = plan_suggestions(db, config, sheets)
    assert second["counts"]["rows_updated"] == 0
    assert second["rows"][0]["action"] == "no_change"


def test_verification_mismatch_is_reported_not_called_success(tmp_path, config):
    db = Database(tmp_path / "library.db")
    _trusted_fixture(db)
    sheets = _FakeSheets([_row("FILE_1")])
    plan = plan_suggestions(db, config, sheets)
    sheets.corrupt_writes = True

    result = apply_suggestions(
        _GateConfig(), db, sheets, plan, plan["preview_hash"], str(tmp_path / "journal.jsonl")
    )

    assert result["applied"] is True
    assert result["status"] == "applied_verification_mismatch"
    assert result["verified"] is False
    assert result["mismatched_cells"]


def test_a_changed_target_cell_refuses_the_apply_as_stale(tmp_path, config):
    db = Database(tmp_path / "library.db")
    _trusted_fixture(db)
    sheets = _FakeSheets([_row("FILE_1")])
    plan = plan_suggestions(db, config, sheets)
    sheets.rows[0][COL[GENRE_HEADER]] = "Hardcore"  # collaborator edit after preview

    result = apply_suggestions(
        _GateConfig(), db, sheets, plan, plan["preview_hash"], str(tmp_path / "journal.jsonl")
    )

    assert result["applied"] is False
    assert result["refused"] == "stale_preview"
    assert sheets.writes == []


def test_http_error_is_a_rejection_with_journalled_intent(tmp_path, config):
    db = Database(tmp_path / "library.db")
    _trusted_fixture(db)
    sheets = _FakeSheets([_row("FILE_1")])
    plan = plan_suggestions(db, config, sheets)
    sheets.write_error = _HttpError("HTTP 400: invalid range", status=400)
    journal = tmp_path / "journal.jsonl"

    result = apply_suggestions(_GateConfig(), db, sheets, plan, plan["preview_hash"], str(journal))

    assert result["applied"] is False
    assert result["refused"] == "batch_rejected"
    assert result["http_status"] == 400
    events = [json.loads(line)["event"] for line in journal.read_text().splitlines()]
    assert events == ["apply_intended", "batch_rejected"]


def test_transport_error_without_status_is_unknown_and_not_retried(tmp_path, config):
    db = Database(tmp_path / "library.db")
    _trusted_fixture(db)
    sheets = _FakeSheets([_row("FILE_1")])
    plan = plan_suggestions(db, config, sheets)
    sheets.write_error = _HttpError("connection reset")
    journal = tmp_path / "journal.jsonl"

    result = apply_suggestions(_GateConfig(), db, sheets, plan, plan["preview_hash"], str(journal))

    assert result["status"] == "unknown"
    assert result["applied"] is False
    assert "re-read" in result["note"]
    assert len([line for line in journal.read_text().splitlines()]) == 2


def test_row_cap_is_enforced_on_plan_and_apply(tmp_path, config):
    db = Database(tmp_path / "library.db")
    _trusted_fixture(db)
    sheets = _FakeSheets([_row("FILE_1")])

    with pytest.raises(ValueError):
        plan_suggestions(db, config, sheets, max_rows=26)

    plan = plan_suggestions(db, config, sheets)
    oversized = {
        **plan,
        "rows": [
            {
                **plan["rows"][0],
                "row": 2 + i,
                "cells": [{**plan["rows"][0]["cells"][0], "range": f"'Tracks'!AB{2 + i}"}],
            }
            for i in range(26)
        ],
    }
    result = apply_suggestions(
        _GateConfig(), db, sheets, oversized, oversized["preview_hash"], str(tmp_path / "j.jsonl")
    )
    assert result["refused"] in ("row_cap_exceeded", "preview_hash_invalid")


def test_missing_headers_block_the_apply_but_not_the_preview(tmp_path, config):
    db = Database(tmp_path / "library.db")
    _trusted_fixture(db)
    sheets = _FakeSheets([_row("FILE_1")], headers=BASE_HEADERS)

    plan = plan_suggestions(db, config, sheets)
    assert plan["missing_headers"] == list(SUGGESTION_HEADERS)
    assert plan["rows"][0]["action"] == "held_missing_columns"

    result = apply_suggestions(
        _GateConfig(), db, sheets, plan, plan["preview_hash"], str(tmp_path / "j.jsonl")
    )
    assert result["refused"] == "missing_headers"


def test_explicit_id_selection_bounds_the_preview(tmp_path, config):
    db = Database(tmp_path / "library.db")
    _trusted_fixture(db)
    _track(db, "FILE_2", title="Other")
    _store(db, "FILE_2", [_sonovault("Techno")])
    sheets = _FakeSheets([_row("FILE_1"), _row("FILE_2")])

    plan = plan_suggestions(db, config, sheets, file_ids=["FILE_2"])

    assert [r["file_id"] for r in plan["rows"]] == ["FILE_2"]
    assert plan["rows"][0]["suggested_genre"] == "Techno"


def test_subgenre_is_only_suggested_when_compatible_with_the_trusted_parent(tmp_path, config):
    db = Database(tmp_path / "library.db")
    _track(db, "FILE_1")
    _store(db, "FILE_1", [_sonovault("Hardstyle", subgenre="Rawstyle")])
    sheets = _FakeSheets([_row("FILE_1")])

    plan = plan_suggestions(db, config, sheets)
    row = plan["rows"][0]

    expected_parent = SUBGENRE_PARENT.get(row["suggested_subgenre"], "") if row["suggested_subgenre"] else ""
    assert expected_parent in ("", "Hardstyle")
    if row["suggested_subgenre"]:
        assert row["suggested_subgenre"] == "Rawstyle"
        assert row["suggested_parent_for_subgenre"] == "Hardstyle"
