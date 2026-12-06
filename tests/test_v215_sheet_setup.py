"""v2.1.5 P1: idempotent, safe additive Tracks column setup (offline fakes only)."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from musicvault.core.sheet_setup import (
    MANUAL_HEADERS,
    USER_GENRE_HEADER,
    USER_SUBGENRE_HEADER,
    apply_sheet_setup,
    build_data_validation_request,
    column_letter,
    plan_sheet_setup,
    resolve_tracks_sheet_id,
)


class _Config:
    def __init__(self, *, enabled: bool = False, dry_run: bool = True):
        self.enabled = enabled
        self.dry_run = dry_run

    def get_bool(self, key: str, default: bool = False) -> bool:
        return self.enabled if key == "SHEET_SETUP_APPLY_ENABLED" else default


class _FakeSheets:
    def __init__(self, headers, metadata=None):
        self.headers = list(headers)
        self.cells = {}
        self.writes = []
        self.expansions = []
        self.batch_requests = []
        self.validation_rules = {}
        # A sheet that already has both owned headers is modelled as already carrying the two
        # matching dropdown rules, so the v2.1.5 idempotence scenario stays a true no-op.
        if USER_GENRE_HEADER in self.headers and USER_SUBGENRE_HEADER in self.headers:
            from musicvault.core.genre import SUBGENRE_PARENT as _SP

            for header in (USER_GENRE_HEADER, USER_SUBGENRE_HEADER):
                values = (
                    sorted({p for p in _SP.values() if p})
                    if header == USER_GENRE_HEADER
                    else sorted(_SP)
                )
                self.validation_rules[self.headers.index(header)] = {
                    "condition": {
                        "type": "ONE_OF_LIST",
                        "values": [{"userEnteredValue": v} for v in values],
                    },
                    "strict": True,
                    "showCustomUi": True,
                }
        self.metadata = metadata or {
            "sheets": [
                {
                    "properties": {
                        "title": "Tracks",
                        "sheetId": 777,
                        "gridProperties": {"columnCount": 28, "rowCount": 100},
                    }
                }
            ]
        }

    def get_spreadsheet_metadata(self, spreadsheet_id):
        return self.metadata

    def read_values(self, spreadsheet_id, range_name, value_render_option=None):
        if re.search(r"![A-Z]*1(?::[A-Z]*1)?$", range_name):
            return [list(self.headers)]
        return [[self.cells.get(range_name, "")]]

    def read_data_validations(self, spreadsheet_id, sheet_title, a1_range):
        match = re.search(r"!([A-Z]+)2", a1_range)
        index = 0
        for ch in (match.group(1) if match else "A"):
            index = index * 26 + (ord(ch) - 64)
        index -= 1
        return {"rule": self.validation_rules.get(index), "rows_read": 1}

    def read_data_validation_span(self, spreadsheet_id, sheet_title, a1_range):
        match = re.search(r"!([A-Z]+)(\d+):[A-Z]+(\d+)", a1_range)
        index = 0
        for ch in (match.group(1) if match else "A"):
            index = index * 26 + (ord(ch) - 64)
        index -= 1
        start_row = int(match.group(2)) if match else 2
        end_row = int(match.group(3)) if match else start_row
        rule = self.validation_rules.get(index)
        return {
            "a1_range": a1_range,
            "start_row": start_row - 1,
            "start_column": index,
            "rows": [{"row": row, "rule": rule} for row in range(start_row, end_row + 1)],
            "rows_returned": max(0, end_row - start_row + 1),
        }

    def ensure_tab_min_columns(self, spreadsheet_id, tab_name, min_cols):
        self.expansions.append((tab_name, min_cols))
        for sheet in self.metadata["sheets"]:
            props = sheet["properties"]
            if props["title"] == tab_name:
                props["gridProperties"]["columnCount"] = max(
                    int(props["gridProperties"]["columnCount"]), int(min_cols)
                )

    def batch_update(self, spreadsheet_id, requests):
        self.batch_requests.append(requests)
        props = self.metadata["sheets"][0]["properties"]["gridProperties"]
        for request in requests:
            if "appendDimension" in request:
                length = int(request["appendDimension"]["length"])
                props["columnCount"] = int(props["columnCount"]) + length
                self.expansions.append(("Tracks", props["columnCount"]))
            elif "setDataValidation" in request:
                spec = request["setDataValidation"]
                self.validation_rules[int(spec["range"]["startColumnIndex"])] = spec["rule"]
            elif "updateCells" in request:
                spec = request["updateCells"]
                start = int(spec["range"]["startColumnIndex"])
                for offset, cell in enumerate(spec["rows"][0]["values"]):
                    value = cell["userEnteredValue"]["stringValue"]
                    index = start + offset
                    while len(self.headers) <= index:
                        self.headers.append("")
                    self.headers[index] = value
                    self.writes.append(
                        {"range": f"'Tracks'!{column_letter(index)}1", "value": value}
                    )
        return {"updatedCells": len(requests)}

    def batch_write_values_raw(self, spreadsheet_id, data):
        for item in data:
            range_name = item["range"]
            value = item["values"][0][0]
            self.writes.append({"range": range_name, "value": value})
            self.cells[range_name] = value
            match = re.search(r"!([A-Z]+)1$", range_name)
            if match:
                index = 0
                for ch in match.group(1):
                    index = index * 26 + (ord(ch) - 64)
                index -= 1
                while len(self.headers) <= index:
                    self.headers.append("")
                self.headers[index] = value
        return {"updatedCells": len(data)}


def _metadata(column_count=28, sheet_id=777):
    return {
        "sheets": [
            {
                "properties": {
                    "title": "Tracks",
                    "sheetId": sheet_id,
                    "gridProperties": {"columnCount": column_count, "rowCount": 100},
                }
            }
        ]
    }


def _base_headers(width=27):
    # A realistic occupied Tracks header row: every legacy column is occupied, so new owned
    # columns append after column 27 rather than filling a gap.
    headers = [f"Field {i}" for i in range(width)]
    headers[0], headers[1] = "Title", "Artist"
    headers[14] = "Drive ID"
    return headers


def _apply_plan(headers=None, rows=None, column_count=28):
    return plan_sheet_setup(
        spreadsheet_id="sheet-123",
        metadata=_metadata(column_count=column_count),
        headers=headers or _base_headers(),
        data_rows=rows or [["Title", "Artist"]],
    )


# ---------------------------------------------------------------------------------------------
# Sheet identity and header discovery
# ---------------------------------------------------------------------------------------------

def test_real_numeric_sheet_id_is_used_instead_of_a_placeholder():
    resolved = resolve_tracks_sheet_id(_metadata(sheet_id=123456789))
    assert resolved == {
        "ok": True,
        "sheet_id": 123456789,
        "tab": "Tracks",
        "grid": {"columnCount": 28, "rowCount": 100},
    }
    plan = _apply_plan()
    assert plan["sheet_id"] == 777
    assert plan["sheet_id_ok"] is True
    assert 0 not in [plan["sheet_id"]]


def test_missing_tracks_tab_or_invalid_id_is_a_hold():
    missing = resolve_tracks_sheet_id({"sheets": []})
    assert missing["ok"] is False
    invalid = resolve_tracks_sheet_id(_metadata(sheet_id="not-a-number"))
    assert invalid["ok"] is False

    plan = plan_sheet_setup(
        spreadsheet_id="sheet-123",
        metadata={"sheets": []},
        headers=_base_headers(),
        data_rows=[],
    )
    assert plan["sheet_id_ok"] is False
    assert any(h["action"] == "sheet_id_unavailable" for h in plan["holds"])


def test_missing_headers_append_after_the_last_occupied_column_not_a_fixed_position():
    headers = _base_headers(width=30)
    headers[29] = "Notes"
    plan = _apply_plan(headers=headers)
    assert plan["missing_headers"] == list(MANUAL_HEADERS)
    assert plan["writes"][0]["column_index"] == 30
    assert plan["writes"][0]["range"] == f"'Tracks'!{column_letter(30)}1"
    assert plan["grid"]["required_column_count"] == 38
    assert plan["grid"]["columns_to_append"] == 10
    assert plan["hold_count"] == 0


def test_reordered_or_partially_present_headers_are_preserved_and_completed():
    headers = _base_headers(width=29)
    headers[4] = USER_GENRE_HEADER
    headers[28] = USER_SUBGENRE_HEADER
    plan = _apply_plan(headers=headers)
    assert plan["columns"][USER_GENRE_HEADER] == 4
    assert plan["columns"][USER_SUBGENRE_HEADER] == 28
    assert USER_GENRE_HEADER not in plan["missing_headers"]
    assert [w["column_index"] for w in plan["writes"]] == [29, 30, 31, 32, 33, 34]
    assert plan["hold_count"] == 0


def test_duplicate_owned_header_is_a_hold_with_no_guess():
    headers = _base_headers()
    headers[3] = USER_SUBGENRE_HEADER
    headers[6] = USER_SUBGENRE_HEADER
    plan = _apply_plan(headers=headers)
    assert any(h["action"] == "duplicate_header" for h in plan["holds"])
    assert plan["hold_count"] >= 1


def test_data_below_a_proposed_header_blocks_the_write():
    rows = [["Title", "Artist"] + [""] * 26 + ["manual data"]]
    plan = _apply_plan(rows=rows)
    below = [h for h in plan["holds"] if h["action"] == "data_below_proposed_header"]
    assert below
    assert below[0]["rows"] == [2]


def test_all_headers_present_is_an_idempotent_no_op(tmp_path):
    headers = _base_headers(width=35)
    for index, name in enumerate(MANUAL_HEADERS, start=27):
        headers[index] = name
    plan = _apply_plan(headers=headers, column_count=35)
    assert plan["already_set_up"] is True
    assert plan["writes"] == []
    result = apply_sheet_setup(
        _FakeSheets(headers, metadata=_metadata(column_count=35)),
        _Config(enabled=True, dry_run=False),
        plan,
        approval_hash=plan["fingerprint"],
        journal_path=str(tmp_path / "journal.jsonl"),
        allow_writes=True,
    )
    assert result["applied"] is True
    assert result["already_applied"] is True
    assert result["writes"] == 0


# ---------------------------------------------------------------------------------------------
# Apply gates and preconditions
# ---------------------------------------------------------------------------------------------

def test_apply_requires_the_exact_fingerprint(tmp_path):
    plan = _apply_plan()
    result = apply_sheet_setup(
        _FakeSheets(_base_headers()),
        _Config(enabled=True, dry_run=False),
        plan,
        approval_hash="wrong",
        journal_path=str(tmp_path / "j.jsonl"),
        allow_writes=True,
    )
    assert result["applied"] is False
    assert result["refused"] == "approval_hash_mismatch"


def test_apply_requires_the_enable_switch_and_dry_run_false(tmp_path):
    plan = _apply_plan()
    result = apply_sheet_setup(
        _FakeSheets(_base_headers()),
        _Config(enabled=True, dry_run=True),
        plan,
        approval_hash=plan["fingerprint"],
        journal_path=str(tmp_path / "j.jsonl"),
    )
    assert result["refused"] == "apply_disabled"

    result = apply_sheet_setup(
        _FakeSheets(_base_headers()),
        _Config(enabled=False, dry_run=False),
        plan,
        approval_hash=plan["fingerprint"],
        journal_path=str(tmp_path / "j.jsonl"),
    )
    assert result["refused"] == "apply_disabled"


def test_apply_requires_a_journal(tmp_path):
    plan = _apply_plan()
    result = apply_sheet_setup(
        _FakeSheets(_base_headers()),
        _Config(enabled=True, dry_run=False),
        plan,
        approval_hash=plan["fingerprint"],
        journal_path="",
        allow_writes=True,
    )
    assert result["refused"] == "journal_required"


def test_apply_refuses_a_stale_header_snapshot(tmp_path):
    plan = _apply_plan()
    service = _FakeSheets(_base_headers())
    service.headers[2] = "Intervening edit"
    result = apply_sheet_setup(
        service,
        _Config(enabled=True, dry_run=False),
        plan,
        approval_hash=plan["fingerprint"],
        journal_path=str(tmp_path / "j.jsonl"),
        allow_writes=True,
    )
    assert result["refused"] == "stale_preview"
    assert service.writes == []


def test_apply_refuses_when_the_preview_has_holds(tmp_path):
    rows = [["Title", "Artist"] + [""] * 26 + ["manual data"]]
    plan = _apply_plan(rows=rows)
    result = apply_sheet_setup(
        _FakeSheets(_base_headers(), metadata=_metadata()),
        _Config(enabled=True, dry_run=False),
        plan,
        approval_hash=plan["fingerprint"],
        journal_path=str(tmp_path / "j.jsonl"),
        allow_writes=True,
    )
    assert result["refused"] == "preview_has_holds"


def test_apply_writes_only_missing_header_cells_verifies_and_journals(tmp_path):
    headers = _base_headers(width=30)
    headers[29] = "Notes"
    # A 30-column grid holding 30 headers is consistent with what the API can actually return.
    plan = _apply_plan(headers=headers, column_count=30)
    service = _FakeSheets(headers, metadata=_metadata(column_count=30))
    journal = tmp_path / "setup.jsonl"
    result = apply_sheet_setup(
        service,
        _Config(enabled=True, dry_run=False),
        plan,
        approval_hash=plan["fingerprint"],
        journal_path=str(journal),
        allow_writes=True,
    )

    assert result["applied"] is True
    assert result["status"] == "completed"
    assert result["writes"] == len(MANUAL_HEADERS)
    assert [w["value"] for w in service.writes] == list(MANUAL_HEADERS)
    assert service.expansions == [("Tracks", 38)]
    assert plan["writes"][0]["column_index"] == 30
    # One ordered batchUpdate: expansion first, then the exact owned header cells.
    assert len(service.batch_requests) == 1
    requests = service.batch_requests[0]
    assert requests[0]["appendDimension"]["length"] == 8
    update = requests[1]["updateCells"]
    assert update["range"]["startColumnIndex"] == 30
    assert update["range"]["endColumnIndex"] == 38
    # The fake started with 30 columns; every unrelated existing header stayed untouched.
    assert service.headers[29] == "Notes"
    entries = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
    events = [entry["event"] for entry in entries]
    assert events.count("batch_intended") == 1
    assert events.count("readback") == 1
    assert all(
        entry["approval_hash"] == plan["fingerprint"]
        for entry in entries
        if "approval_hash" in entry
    )
    assert plan["rollback"]["restore"]


def test_native_validation_uses_a_real_numeric_sheet_id():
    request = build_data_validation_request(777, 27, USER_GENRE_HEADER)
    rule = request["setDataValidation"]
    assert rule["range"]["sheetId"] == 777
    assert rule["range"]["startColumnIndex"] == 27
    assert rule["rule"]["condition"]["type"] == "ONE_OF_LIST"
    with pytest.raises(ValueError):
        build_data_validation_request(0, 27, "Legacy Genre")
