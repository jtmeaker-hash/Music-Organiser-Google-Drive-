"""v2.1.6 P0A: sheet-setup installs the two user-owned ONE_OF_LIST dropdowns.

The fake models the parts of the Sheets API this change depends on:

* every read (``values.get`` and the ``spreadsheets.get`` validation read) is rejected with
  HTTP 400 when its range exceeds the current grid;
* ``appendDimension`` grows the grid and later requests in the same ``batchUpdate`` are validated
  against the expanded grid, in order;
* ``setDataValidation`` stores the rule per column and a repeated identical rule is not treated as
  a change;
* a rejected ``batchUpdate`` applies nothing.

No network, credentials or real spreadsheet identifiers are used.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import types

import pytest

from musicvault.core.genre import SUBGENRE_PARENT
from musicvault.core.sheet_setup import (
    MANUAL_HEADERS,
    USER_GENRE_HEADER,
    USER_SUBGENRE_HEADER,
    apply_sheet_setup,
    column_letter,
    plan_sheet_setup,
    read_validation_states,
)

SPREADSHEET_ID = "fake-spreadsheet"
TAB = "Tracks"
GENRE_VALUES = sorted({p for p in SUBGENRE_PARENT.values() if p})
SUBGENRE_VALUES = sorted(SUBGENRE_PARENT)


class FakeHttpError(Exception):
    def __init__(self, status: int, message: str):
        self.status = status
        self.message = message
        self.resp = types.SimpleNamespace(status=status)
        super().__init__(f"HTTP {status}: {message}")


def _col_index(letters: str) -> int:
    index = 0
    for ch in letters:
        index = index * 26 + (ord(ch) - 64)
    return index - 1


def _a1(index: int) -> str:
    return column_letter(index)


def _rule(values, *, strict=True, show_custom_ui=True, condition="ONE_OF_LIST"):
    return {
        "condition": {
            "type": condition,
            "values": [{"userEnteredValue": v} for v in values],
        },
        "strict": strict,
        "showCustomUi": show_custom_ui,
    }


class DropdownFakeSheets:
    def __init__(
        self,
        *,
        headers,
        column_count: int,
        row_count: int = 3100,
        sheet_id: int = 777,
        validation_rules=None,
        supports_validation_reads: bool = True,
    ):
        self.headers = [str(h or "") for h in headers]
        self.column_count = int(column_count)
        self.row_count = int(row_count)
        self.sheet_id = int(sheet_id)
        self.cells = {}
        self.validation_rules = dict(validation_rules or {})
        self.supports_validation_reads = supports_validation_reads
        self.read_ranges = []
        self.batch_update_calls = []
        self.validations = []
        self.fail_batch = None
        self.drop_validation_after_apply = []
        self.fail_validation_read_after_apply = False

    # -- metadata ------------------------------------------------------------------------------
    def get_spreadsheet_metadata(self, spreadsheet_id):
        return {
            "properties": {"title": "Library"},
            "sheets": [
                {
                    "properties": {
                        "sheetId": self.sheet_id,
                        "title": TAB,
                        "index": 0,
                        "gridProperties": {
                            "rowCount": self.row_count,
                            "columnCount": self.column_count,
                        },
                    }
                }
            ],
        }

    # -- ranges --------------------------------------------------------------------------------
    def _parse(self, range_name: str):
        body = range_name.split("!", 1)[1] if "!" in range_name else range_name
        body = body.replace("$", "")
        match = re.fullmatch(r"([A-Z]*)(\d*)(?::([A-Z]*)(\d*))?", body)
        if not match:
            raise FakeHttpError(400, f"Unable to parse range: {range_name}")
        start_col_letters, start_row, end_col_letters, end_row = match.groups()
        start_col = _col_index(start_col_letters) if start_col_letters else 0
        end_col = (_col_index(end_col_letters) + 1) if end_col_letters else self.column_count
        start_row_index = (int(start_row) - 1) if start_row else 0
        if end_row:
            end_row_index = int(end_row)
        elif start_row:
            end_row_index = self.row_count
        else:
            end_row_index = self.row_count
        return start_row_index, end_row_index, start_col, end_col

    def _check_range(self, range_name, start_row, end_row, start_col, end_col):
        if start_col < 0 or end_col > self.column_count or start_col >= self.column_count:
            raise FakeHttpError(
                400,
                f"Range ({TAB}!{range_name}) exceeds grid limits. "
                f"Max rows: {self.row_count}, max columns: {self.column_count}",
            )
        if start_row < 0 or end_row > self.row_count or end_row <= start_row:
            raise FakeHttpError(
                400,
                f"Range ({TAB}!{range_name}) exceeds grid limits. "
                f"Max rows: {self.row_count}, max columns: {self.column_count}",
            )

    # -- reads ---------------------------------------------------------------------------------
    def read_values(self, spreadsheet_id, range_name, value_render_option=None):
        self.read_ranges.append(range_name)
        start_row, end_row, start_col, end_col = self._parse(range_name)
        self._check_range(range_name, start_row, end_row, start_col, end_col)
        rows = []
        for row_index in range(start_row, end_row):
            row = []
            for col_index in range(start_col, end_col):
                if row_index == 0:
                    value = self.headers[col_index] if col_index < len(self.headers) else ""
                else:
                    value = str(self.cells.get((row_index, col_index), "") or "")
                row.append(value)
            while row and not row[-1]:
                row.pop()
            rows.append(row)
        while rows and not any(row for row in rows):
            rows.pop()
        return rows

    def fetch_header_row(self, spreadsheet_id, range_name="Tracks!1:1"):
        rows = self.read_values(spreadsheet_id, range_name)
        return rows[0] if rows else []

    def fetch_master_rows(self, spreadsheet_id, range_name="Tracks!A2:AA"):
        return self.read_values(spreadsheet_id, range_name)

    def read_data_validations(self, spreadsheet_id, sheet_title, a1_range):
        if not self.supports_validation_reads:
            raise FakeHttpError(400, "This fake does not support validation reads")
        if self.fail_validation_read_after_apply and self.batch_update_calls:
            raise FakeHttpError(503, "The service is currently unavailable.")
        start_row, end_row, start_col, end_col = self._parse(a1_range)
        self._check_range(a1_range, start_row, end_row, start_col, end_col)
        return {"rule": copy.deepcopy(self.validation_rules.get(start_col)), "rows_read": 1}

    def read_data_validation_span(self, spreadsheet_id, sheet_title, a1_range):
        if not self.supports_validation_reads:
            raise FakeHttpError(400, "This fake does not support validation reads")
        if self.fail_validation_read_after_apply and self.batch_update_calls:
            raise FakeHttpError(503, "The service is currently unavailable.")
        start_row, end_row, start_col, end_col = self._parse(a1_range)
        self._check_range(a1_range, start_row, end_row, start_col, end_col)
        rule = copy.deepcopy(self.validation_rules.get(start_col))
        return {
            "a1_range": a1_range,
            "start_row": start_row,
            "start_column": start_col,
            "rows": [{"row": row + 1, "rule": rule} for row in range(start_row, end_row)],
            "rows_returned": max(0, end_row - start_row),
        }

    # -- writes --------------------------------------------------------------------------------
    def batch_update(self, spreadsheet_id, requests):
        self.batch_update_calls.append(copy.deepcopy(requests))
        if self.fail_batch is not None:
            raise self.fail_batch
        for request in requests:
            if "appendDimension" in request:
                spec = request["appendDimension"]
                if int(spec["sheetId"]) != self.sheet_id:
                    raise FakeHttpError(400, "Invalid sheetId in appendDimension")
                length = int(spec["length"])
                if length <= 0:
                    raise FakeHttpError(400, "appendDimension length must be positive")
                self.column_count += length
            elif "updateCells" in request:
                spec = request["updateCells"]
                grid_range = spec["range"]
                start_row = int(grid_range.get("startRowIndex", 0))
                end_row = int(grid_range.get("endRowIndex", start_row + 1))
                start_col = int(grid_range.get("startColumnIndex", 0))
                end_col = int(grid_range.get("endColumnIndex", start_col + 1))
                if int(grid_range["sheetId"]) != self.sheet_id:
                    raise FakeHttpError(400, "Invalid sheetId in updateCells")
                self._check_range(
                    f"{_a1(start_col)}{start_row + 1}:{_a1(end_col - 1)}{end_row}",
                    start_row,
                    end_row,
                    start_col,
                    end_col,
                )
                if spec.get("fields") != "userEnteredValue":
                    raise FakeHttpError(400, "This apply must write only userEnteredValue")
                for row_offset, row in enumerate(spec.get("rows") or []):
                    for col_offset, cell in enumerate(row.get("values") or []):
                        value = str(
                            ((cell.get("userEnteredValue") or {}).get("stringValue")) or ""
                        )
                        self._set_header(start_col + col_offset, value)
            elif "setDataValidation" in request:
                spec = request["setDataValidation"]
                grid_range = spec["range"]
                start_row = int(grid_range.get("startRowIndex", 0))
                end_row = int(grid_range.get("endRowIndex", self.row_count))
                start_col = int(grid_range.get("startColumnIndex", 0))
                end_col = int(grid_range.get("endColumnIndex", start_col + 1))
                self._check_range(
                    f"{_a1(start_col)}{start_row + 1}",
                    start_row,
                    min(end_row, self.row_count),
                    start_col,
                    end_col,
                )
                if start_row != 1:
                    raise FakeHttpError(400, "validation must start at the first data row")
                self.validation_rules[start_col] = copy.deepcopy(spec["rule"])
                self.validations.append(copy.deepcopy(spec))
            else:
                raise FakeHttpError(400, f"Unsupported request: {sorted(request)}")
        for col_index in self.drop_validation_after_apply:
            self.validation_rules.pop(int(col_index), None)
        return {"spreadsheetId": "redacted-by-fake", "replies": [{} for _ in requests]}

    def _set_header(self, col: int, value: str):
        while len(self.headers) <= col:
            self.headers.append("")
        self.headers[col] = value

    def ensure_tab_min_columns(self, spreadsheet_id, tab_name, min_cols):
        raise AssertionError("sheet-setup must expand inside one batchUpdate")


class _Config:
    def __init__(self, *, enabled: bool = True, dry_run: bool = False):
        self.enabled = enabled
        self.dry_run = dry_run

    def get_bool(self, key: str, default: bool = False) -> bool:
        return self.enabled if key == "SHEET_SETUP_APPLY_ENABLED" else default


def _headers(width: int = 27):
    headers = [f"Field {i}" for i in range(width)]
    headers[0], headers[1] = "Title", "Artist"
    headers[14] = "Drive ID"
    return headers


def _with_manual_headers(width: int = 35):
    headers = _headers(width)
    for index, name in enumerate(MANUAL_HEADERS, start=27):
        headers[index] = name
    return headers


def _plan(service, *, with_states: bool = True):
    metadata = service.get_spreadsheet_metadata(SPREADSHEET_ID)
    headers = service.read_values(SPREADSHEET_ID, f"'{TAB}'!A1:{column_letter(service.column_count - 1)}1")
    headers = headers[0] if headers else []
    rows = service.read_values(
        SPREADSHEET_ID, f"'{TAB}'!A2:{column_letter(service.column_count - 1)}"
    )
    states = None
    error = ""
    if with_states:
        observed = read_validation_states(service, SPREADSHEET_ID, metadata, headers)
        states = observed["states"]
        error = observed["error"]
    return plan_sheet_setup(
        spreadsheet_id=SPREADSHEET_ID,
        metadata=metadata,
        headers=headers,
        data_rows=rows,
        validation_states=states,
        validation_error=error,
    )


def _apply(service, plan, tmp_path, *, config=None, approval_hash=None):
    return apply_sheet_setup(
        service,
        config or _Config(),
        plan,
        approval_hash=approval_hash if approval_hash is not None else plan["fingerprint"],
        journal_path=str(tmp_path / "setup.jsonl"),
        allow_writes=True,
    )


def _rules_by_header(plan):
    return {request["header"]: request for request in plan["validation_preview"]["requests"]}


# ---------------------------------------------------------------------------------------------
# Installation in the one atomic batch
# ---------------------------------------------------------------------------------------------

def test_apply_installs_headers_and_both_dropdowns_in_one_ordered_batch(tmp_path):
    service = DropdownFakeSheets(headers=_headers(27), column_count=27)
    plan = _plan(service)
    assert plan["hold_count"] == 0
    assert plan["validation_preview"]["installed_by_apply"] is True
    assert {r["header"]: r["state"] for r in plan["validation_preview"]["requests"]} == {
        USER_GENRE_HEADER: "missing",
        USER_SUBGENRE_HEADER: "missing",
    }

    result = _apply(service, plan, tmp_path)

    assert result["applied"] is True, result.get("detail")
    assert result["status"] == "completed"
    assert result["validation_installed"] is True
    assert len(service.batch_update_calls) == 1
    requests = service.batch_update_calls[0]
    assert [next(iter(request)) for request in requests] == [
        "appendDimension",
        "updateCells",
        "setDataValidation",
        "setDataValidation",
    ]
    genre = requests[2]["setDataValidation"]
    subgenre = requests[3]["setDataValidation"]
    assert genre["range"] == {
        "sheetId": 777,
        "startRowIndex": 1,
        "startColumnIndex": 27,
        "endColumnIndex": 28,
    }
    assert subgenre["range"]["startColumnIndex"] == 31
    assert subgenre["range"]["endColumnIndex"] == 32
    assert [v["userEnteredValue"] for v in genre["rule"]["condition"]["values"]] == GENRE_VALUES
    assert [v["userEnteredValue"] for v in subgenre["rule"]["condition"]["values"]] == SUBGENRE_VALUES
    assert genre["rule"]["strict"] is True and genre["rule"]["showCustomUi"] is True
    # The rules landed on the real columns, and the headers were written too.
    assert service.validation_rules[27]["condition"]["type"] == "ONE_OF_LIST"
    assert service.validation_rules[31]["condition"]["type"] == "ONE_OF_LIST"
    assert service.headers[27:35] == list(MANUAL_HEADERS)


def test_headers_present_but_validation_missing_installs_only_the_rules(tmp_path):
    service = DropdownFakeSheets(headers=_with_manual_headers(35), column_count=35)
    plan = _plan(service)
    assert plan["writes"] == []
    assert plan["already_set_up"] is True  # header-level no-op
    assert plan["validation_setup_complete"] is False

    result = _apply(service, plan, tmp_path)

    assert result["applied"] is True
    assert result["writes"] == 0
    assert result["validation_writes"] == 2
    assert result["already_applied"] is False
    assert len(service.batch_update_calls) == 1
    assert [next(iter(request)) for request in service.batch_update_calls[0]] == [
        "setDataValidation",
        "setDataValidation",
    ]


def test_second_run_after_success_is_a_true_noop(tmp_path):
    service = DropdownFakeSheets(headers=_headers(27), column_count=27)
    assert _apply(service, _plan(service), tmp_path)["applied"] is True
    calls = len(service.batch_update_calls)

    again = _plan(service)
    assert again["validation_setup_complete"] is True
    repeat = _apply(service, again, tmp_path / "repeat")

    assert repeat["applied"] is True
    assert repeat["already_applied"] is True
    assert repeat["validation_installed"] is True
    assert repeat["writes"] == 0
    assert len(service.batch_update_calls) == calls


def test_an_identical_existing_rule_is_left_alone(tmp_path):
    service = DropdownFakeSheets(
        headers=_with_manual_headers(35),
        column_count=35,
        validation_rules={27: _rule(GENRE_VALUES)},
    )
    plan = _plan(service)
    states = {r["header"]: r["state"] for r in plan["validation_preview"]["requests"]}
    assert states == {USER_GENRE_HEADER: "already_installed", USER_SUBGENRE_HEADER: "missing"}

    result = _apply(service, plan, tmp_path)

    assert result["applied"] is True
    assert result["validation_writes"] == 1
    requests = service.batch_update_calls[0]
    assert [next(iter(request)) for request in requests] == ["setDataValidation"]
    assert requests[0]["setDataValidation"]["range"]["startColumnIndex"] == 31


def test_a_different_rule_is_a_validation_conflict_hold_and_never_overwritten(tmp_path):
    foreign = _rule(["OnlyThisValue"])
    service = DropdownFakeSheets(
        headers=_with_manual_headers(35),
        column_count=35,
        validation_rules={27: foreign},
    )
    plan = _plan(service)
    assert any(hold["action"] == "validation_conflict" for hold in plan["holds"])
    assert plan["hold_count"] >= 1

    result = _apply(service, plan, tmp_path)

    assert result["applied"] is False
    assert result["refused"] == "preview_has_holds"
    assert service.batch_update_calls == []


def test_apply_rechecks_the_live_rule_and_refuses_a_preexisting_foreign_rule(tmp_path):
    # A plan generated without a preview-time rule read (states unverified) must still fail closed.
    service = DropdownFakeSheets(headers=_with_manual_headers(35), column_count=35)
    plan = _plan(service, with_states=False)
    assert plan["hold_count"] == 0
    service.validation_rules[27] = _rule(["OnlyThisValue"])

    result = _apply(service, plan, tmp_path)

    assert result["applied"] is False
    assert result["refused"] == "validation_conflict"
    assert result["observed_rule"]["values"] == ["OnlyThisValue"]
    assert service.batch_update_calls == []
    assert service.validation_rules[27]["condition"]["values"][0]["userEnteredValue"] == "OnlyThisValue"


def test_unreadable_rules_refuse_rather_than_claim_installation(tmp_path):
    service = DropdownFakeSheets(
        headers=_with_manual_headers(35),
        column_count=35,
        supports_validation_reads=False,
    )
    plan = _plan(service)
    assert plan["validation_preview"]["read_error"] == "validation_read_failed"
    assert any(hold["action"] == "validation_readback_unavailable" for hold in plan["holds"])

    result = _apply(service, plan, tmp_path)
    assert result["applied"] is False
    assert result["refused"] == "preview_has_holds"
    assert service.batch_update_calls == []


def test_a_service_without_rule_reads_is_reported_and_refused(tmp_path):
    class _NoRuleReads:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            if name in {"read_data_validations", "read_data_validation_span"}:
                raise AttributeError(name)
            return getattr(self._inner, name)

    inner = DropdownFakeSheets(headers=_with_manual_headers(35), column_count=35)
    service = _NoRuleReads(inner)
    plan = _plan(service)
    assert plan["validation_preview"]["read_error"] == "validation_readback_unavailable"

    direct = _plan(inner, with_states=False)
    result = _apply(service, direct, tmp_path)
    assert result["applied"] is False
    assert result["refused"] == "validation_readback_unavailable"
    assert inner.batch_update_calls == []


def test_a_rejected_batch_writes_no_header_and_no_rule(tmp_path):
    service = DropdownFakeSheets(headers=_headers(27), column_count=27)
    plan = _plan(service)
    service.fail_batch = FakeHttpError(400, "Invalid requests[2].setDataValidation: range")

    result = _apply(service, plan, tmp_path)

    assert result["applied"] is False
    assert result["refused"] == "batch_update_rejected"
    assert service.column_count == 27
    assert service.headers[27:35] == []
    assert service.validation_rules == {}
    events = [
        json.loads(line)["event"]
        for line in (tmp_path / "setup.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert "batch_intended" in events and "batch_failed" in events
    intended = [
        json.loads(line)
        for line in (tmp_path / "setup.jsonl").read_text(encoding="utf-8").splitlines()
        if json.loads(line)["event"] == "batch_intended"
    ][0]
    assert intended["validation_installed"] is True
    assert {entry["header"] for entry in intended["validation_intended"]} == {
        USER_GENRE_HEADER,
        USER_SUBGENRE_HEADER,
    }


def test_a_missing_rule_on_readback_is_partial_not_success(tmp_path):
    service = DropdownFakeSheets(headers=_headers(27), column_count=27)
    plan = _plan(service)
    service.drop_validation_after_apply = [31]

    result = _apply(service, plan, tmp_path)

    assert result["applied"] is False
    assert result["status"] == "partial"
    assert result["refused"] == "validation_readback_mismatch"
    assert result["validation_missing"] == [USER_SUBGENRE_HEADER]
    assert result["observed"]["validation_readback"] == "mismatch"


def test_a_validation_read_error_after_the_batch_is_unknown(tmp_path):
    service = DropdownFakeSheets(headers=_headers(27), column_count=27)
    plan = _plan(service)
    service.fail_validation_read_after_apply = True

    result = _apply(service, plan, tmp_path)

    assert result["applied"] is False
    assert result["status"] == "unknown"
    assert result["validation_readback"] == "unavailable"


# ---------------------------------------------------------------------------------------------
# Grid bounds, approvals and gates
# ---------------------------------------------------------------------------------------------

def test_no_read_ever_leaves_the_current_grid(tmp_path):
    service = DropdownFakeSheets(headers=_headers(27), column_count=27)
    plan = _plan(service)
    # Everything the preview read happened before the expansion, so it must fit 27 columns.
    for range_name in service.read_ranges:
        start_row, end_row, start_col, end_col = service._parse(range_name)
        assert 0 <= start_col < 27
        assert end_col <= 27
        assert end_row <= service.row_count
    assert _apply(service, plan, tmp_path)["applied"] is True
    # The read-back runs after the atomic expansion, so it must fit the expanded grid.
    assert service.read_ranges
    for range_name in service.read_ranges:
        start_row, end_row, start_col, end_col = service._parse(range_name)
        assert end_col <= service.column_count


def test_an_old_v2151_fingerprint_cannot_authorise_validation_writes(tmp_path):
    service = DropdownFakeSheets(headers=_headers(27), column_count=27)
    plan = _plan(service)
    writes = [
        {
            "range": w["range"],
            "column_index": int(w["column_index"]),
            "value": w["value"],
        }
        for w in plan["writes"]
    ]
    old_payload = {
        "version": "v2.1.5.1",
        "spreadsheet_id": SPREADSHEET_ID,
        "sheet_id": 777,
        "headers": plan["_headers_snapshot"],
        "writes": writes,
        "expansion": 8,
    }
    old_hash = hashlib.sha256(
        json.dumps(old_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert old_hash != plan["fingerprint"]

    result = _apply(service, plan, tmp_path, approval_hash=old_hash)
    assert result["applied"] is False
    assert result["refused"] == "approval_hash_mismatch"
    assert service.batch_update_calls == []


@pytest.mark.parametrize("enabled,dry_run", [(False, False), (True, True)])
def test_a_validation_only_write_still_requires_both_gates(tmp_path, enabled, dry_run):
    service = DropdownFakeSheets(headers=_with_manual_headers(35), column_count=35)
    plan = _plan(service)
    result = apply_sheet_setup(
        service,
        _Config(enabled=enabled, dry_run=dry_run),
        plan,
        approval_hash=plan["fingerprint"],
        journal_path=str(tmp_path / "setup.jsonl"),
    )
    assert result["applied"] is False
    assert result["refused"] == "apply_disabled"
    assert service.batch_update_calls == []


def test_the_fingerprint_covers_the_validation_values():
    from musicvault.core.sheet_setup import _setup_fingerprint

    def fp(values):
        return _setup_fingerprint(
            SPREADSHEET_ID,
            777,
            ["Title", "Artist"],
            [],
            0,
            [
                {
                    "header": USER_GENRE_HEADER,
                    "column_index": 27,
                    "values": values,
                }
            ],
        )

    assert fp(GENRE_VALUES) != fp(["Hardstyle"])
    # An approval produced from the v2.1.5.1 payload (no validation key) can never match.
    legacy = hashlib.sha256(
        json.dumps(
            {
                "version": "v2.1.5.1",
                "spreadsheet_id": SPREADSHEET_ID,
                "sheet_id": 777,
                "headers": ["Title", "Artist"],
                "writes": [],
                "expansion": 0,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    assert legacy != fp(GENRE_VALUES)


def test_read_only_sheets_service_also_exposes_the_rule_reader():
    """The CLI preview uses the read-only service; it must be able to read rules, not always hold."""
    from musicvault.services.sheets import ControlledSheetsService, SheetsService

    assert hasattr(SheetsService, "read_data_validations")
    assert hasattr(ControlledSheetsService, "read_data_validations")
