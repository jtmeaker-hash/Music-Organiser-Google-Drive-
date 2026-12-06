"""v2.1.5.1 hotfix: grid-aware sheet-setup apply (offline fake Sheets API only).

The fake models the real Sheets API closely enough to reproduce the live failure:

* every read (``values.get``) is rejected with HTTP 400 when its range exceeds the current grid,
  exactly like ``Range (Tracks!AB1) exceeds grid limits. Max rows: 3100, max columns: 27.``;
* every write (``values.batchUpdate`` / ``spreadsheets.batchUpdate``) is rejected when out of grid;
* ``appendDimension`` grows the grid and later requests in the same ``batchUpdate`` are validated
  against the *expanded* grid, in order;
* a failed ``batchUpdate`` applies nothing (the API validates the whole request before applying).

No network, credentials or real spreadsheet identifiers are used.
"""
from __future__ import annotations

import copy
import re
import types

import pytest

from musicvault.core.sheet_setup import (
    MANUAL_HEADERS,
    USER_GENRE_HEADER,
    USER_SUBGENRE_HEADER,
    apply_sheet_setup,
    column_letter,
    plan_sheet_setup,
)
from musicvault.services.sheets import _col_letter as _svc_col_letter

SPREADSHEET_ID = "fake-spreadsheet"
TAB = "Tracks"


class FakeHttpError(Exception):
    """Mimics googleapiclient.errors.HttpError closely enough for refusal classification."""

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


class GridFakeSheets:
    def __init__(
        self,
        *,
        headers,
        column_count: int,
        row_count: int = 3100,
        sheet_id: int = 777,
        cells=None,
    ):
        self.headers = [str(h or "") for h in headers]
        self.column_count = int(column_count)
        self.row_count = int(row_count)
        self.sheet_id = int(sheet_id)
        # (row_index0, column_index0) -> raw entered value. A value starting with "=" is a formula
        # that FORMATTED_VALUE renders as an empty string (the real API's default).
        self.cells = dict(cells or {})
        self.read_ranges = []
        self.read_render_options = []
        self.batch_update_calls = []
        self.value_write_calls = []
        self.expansions = []
        self.validations = []
        self.validation_rules = {}
        # Failure injection.
        self.fail_metadata = False
        self.fail_header_read = False
        self.fail_batch = None  # exception instance to raise from batch_update
        self.fail_readback = False
        self.drop_headers_after_apply = []
        self.swap_headers_after_apply = None

    # -- metadata ------------------------------------------------------------------------------
    def get_spreadsheet_metadata(self, spreadsheet_id):
        if self.fail_metadata:
            raise FakeHttpError(503, "The service is currently unavailable.")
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

    # -- range parsing -------------------------------------------------------------------------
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

    def _check_range(self, range_name: str, start_row: int, end_row: int, start_col: int, end_col: int):
        if start_col < 0 or end_col > self.column_count or start_col >= self.column_count:
            raise FakeHttpError(
                400,
                f"Range ({TAB}!{range_name}) exceeds grid limits. "
                f"Max rows: {self.row_count}, max columns: {self.column_count}",
            )
        if start_row < 0 or end_row > self.row_count or (end_row <= start_row):
            raise FakeHttpError(
                400,
                f"Range ({TAB}!{range_name}) exceeds grid limits. "
                f"Max rows: {self.row_count}, max columns: {self.column_count}",
            )

    # -- reads ---------------------------------------------------------------------------------
    def read_values(self, spreadsheet_id, range_name, value_render_option=None):
        self.read_ranges.append(range_name)
        self.read_render_options.append(value_render_option)
        start_row, end_row, start_col, end_col = self._parse(range_name)
        self._check_range(range_name, start_row, end_row, start_col, end_col)
        if self.fail_readback and self.batch_update_calls:
            raise FakeHttpError(503, "The service is currently unavailable.")
        if self.fail_header_read and start_row == 0 and end_row == 1:
            raise FakeHttpError(403, "The caller does not have permission")
        rows = []
        for row_index in range(start_row, end_row):
            row = []
            for col_index in range(start_col, end_col):
                if row_index == 0:
                    value = (
                        self.headers[col_index] if col_index < len(self.headers) else ""
                    )
                else:
                    value = str(self.cells.get((row_index, col_index), "") or "")
                if value.startswith("=") and value_render_option != "FORMULA":
                    value = ""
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
        start_row, end_row, start_col, end_col = self._parse(a1_range)
        self._check_range(a1_range, start_row, end_row, start_col, end_col)
        return {
            "rule": copy.deepcopy(self.validation_rules.get(start_col)),
            "rows_read": 1,
        }

    def read_data_validation_span(self, spreadsheet_id, sheet_title, a1_range):
        start_row, end_row, start_col, end_col = self._parse(a1_range)
        self._check_range(a1_range, start_row, end_row, start_col, end_col)
        rule = self.validation_rules.get(start_col)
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
            # The real API validates the whole request before applying anything.
            raise self.fail_batch
        for request in requests:
            if "appendDimension" in request:
                spec = request["appendDimension"]
                if int(spec["sheetId"]) != self.sheet_id:
                    raise FakeHttpError(400, "Invalid sheetId in appendDimension")
                if spec["dimension"] != "COLUMNS":
                    raise FakeHttpError(400, "Only COLUMNS is modelled by this fake")
                length = int(spec["length"])
                if length <= 0:
                    raise FakeHttpError(400, "appendDimension length must be positive")
                self.column_count += length
                self.expansions.append((TAB, self.column_count))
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
                    f"{_svc_col_letter(start_col)}{start_row + 1}:"
                    f"{_svc_col_letter(end_col - 1)}{end_row}",
                    start_row,
                    end_row,
                    start_col,
                    end_col,
                )
                if spec.get("fields") != "userEnteredValue":
                    raise FakeHttpError(400, "This hotfix must write only userEnteredValue")
                rows = spec.get("rows") or []
                for row_offset, row in enumerate(rows):
                    for col_offset, cell in enumerate(row.get("values") or []):
                        value = str(
                            ((cell.get("userEnteredValue") or {}).get("stringValue")) or ""
                        )
                        self._set_cell(start_row + row_offset, start_col + col_offset, value)
            elif "setDataValidation" in request:
                spec = request["setDataValidation"]
                grid_range = spec["range"]
                start_row = int(grid_range.get("startRowIndex", 0))
                end_row = int(grid_range.get("endRowIndex", self.row_count))
                start_col = int(grid_range.get("startColumnIndex", 0))
                end_col = int(grid_range.get("endColumnIndex", start_col + 1))
                self._check_range(
                    f"{_svc_col_letter(start_col)}{start_row + 1}",
                    start_row,
                    min(end_row, self.row_count),
                    start_col,
                    end_col,
                )
                self.validation_rules[start_col] = copy.deepcopy(spec["rule"])
                self.validations.append(copy.deepcopy(spec))
            else:
                raise FakeHttpError(400, f"Unsupported request: {sorted(request)}")
        for col_index in self.drop_headers_after_apply:
            self._set_cell(0, int(col_index), "")
        if self.swap_headers_after_apply:
            first, second = self.swap_headers_after_apply
            self.headers[first], self.headers[second] = self.headers[second], self.headers[first]
        return {"spreadsheetId": "redacted-by-fake", "replies": [{} for _ in requests]}

    def _set_cell(self, row: int, col: int, value: str):
        self.cells[(row, col)] = value
        if row == 0:
            while len(self.headers) <= col:
                self.headers.append("")
            self.headers[col] = value

    def batch_write_values_raw(self, spreadsheet_id, data):
        self.value_write_calls.append(copy.deepcopy(data))
        for item in data:
            start_row, end_row, start_col, end_col = self._parse(item["range"])
            self._check_range(item["range"], start_row, end_row, start_col, end_col)
            value = str(item["values"][0][0])
            self._set_cell(start_row, start_col, value)
        return {"updatedCells": len(data)}

    def ensure_tab_min_columns(self, spreadsheet_id, tab_name, min_cols):
        raise AssertionError(
            "sheet-setup must expand the grid inside one batchUpdate, not a separate call"
        )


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


def _build_plan(service: GridFakeSheets):
    metadata = service.get_spreadsheet_metadata(SPREADSHEET_ID)
    headers = service.fetch_header_row(SPREADSHEET_ID, "Tracks!1:1")
    last_col = _svc_col_letter(max(27, len(headers)))
    rows = service.fetch_master_rows(SPREADSHEET_ID, f"Tracks!A2:{last_col}")
    return plan_sheet_setup(
        spreadsheet_id=SPREADSHEET_ID,
        metadata=metadata,
        headers=headers,
        data_rows=rows,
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


# ---------------------------------------------------------------------------------------------
# The reproduced live defect
# ---------------------------------------------------------------------------------------------

def test_regression_27_column_grid_apply_never_reads_the_not_yet_existing_target_cell(tmp_path):
    """Live v2.1.5 failed with target_read_failed: Range (Tracks!AB1) exceeds grid limits.

    Applying on the real 27-column Tracks grid (8 headers -> 35 columns) must expand the grid and
    write the headers without ever reading an out-of-grid cell first.
    """
    service = GridFakeSheets(headers=_headers(27), column_count=27)
    plan = _build_plan(service)
    assert plan["hold_count"] == 0
    assert plan["grid"]["current_column_count"] == 27
    assert plan["grid"]["required_column_count"] == 35
    assert plan["grid"]["columns_to_append"] == 8
    assert [w["range"] for w in plan["writes"]] == [
        f"'{TAB}'!{column_letter(index)}1" for index in range(27, 35)
    ]

    result = _apply(service, plan, tmp_path)

    assert result["refused"] == "", result.get("detail")
    assert result["applied"] is True
    assert result["status"] == "completed"
    assert service.column_count == 35
    assert service.headers[27:35] == list(MANUAL_HEADERS)
    # No read ever left the 27-column grid, and no target cell was probed before expansion.
    assert not any(
        rng.endswith(f"!{column_letter(index)}1")
        for rng in service.read_ranges
        for index in range(27, 35)
    )
    assert service.value_write_calls == []


# ---------------------------------------------------------------------------------------------
# One ordered, atomic batchUpdate
# ---------------------------------------------------------------------------------------------

def test_apply_uses_one_ordered_batch_update_expanding_only_the_needed_columns(tmp_path):
    service = GridFakeSheets(headers=_headers(27), column_count=27)
    plan = _build_plan(service)
    result = _apply(service, plan, tmp_path)

    assert result["applied"] is True
    assert len(service.batch_update_calls) == 1
    requests = service.batch_update_calls[0]
    # One atomic batch: expansion, the exact header cells, then the two owned dropdown rules.
    assert [list(request) for request in requests] == [
        ["appendDimension"],
        ["updateCells"],
        ["setDataValidation"],
        ["setDataValidation"],
    ]
    assert list(requests[0]) == ["appendDimension"]
    assert requests[0]["appendDimension"] == {
        "sheetId": 777,
        "dimension": "COLUMNS",
        "length": 8,
    }
    assert list(requests[1]) == ["updateCells"]
    update = requests[1]["updateCells"]
    assert update["range"] == {
        "sheetId": 777,
        "startRowIndex": 0,
        "endRowIndex": 1,
        "startColumnIndex": 27,
        "endColumnIndex": 35,
    }
    assert [cell["userEnteredValue"]["stringValue"] for cell in update["rows"][0]["values"]] == list(
        MANUAL_HEADERS
    )
    assert update["fields"] == "userEnteredValue"
    # v2.1.6 installs the two flat user dropdowns in the same ordered batch.
    assert [spec["range"]["startColumnIndex"] for spec in service.validations] == [27, 31]
    assert all(spec["range"]["startRowIndex"] == 1 for spec in service.validations)
    assert service.value_write_calls == []


def test_preview_reads_are_bounded_to_a_narrow_grid(capsys):
    """The read-only preview must not request Tracks!A2:AA on a grid narrower than 27 columns."""
    from musicvault.cli.commands import run_sheet_setup

    class _RunConfig:
        sheet_id = SPREADSHEET_ID
        dry_run = True

        def known_secrets(self):
            return []

    service = GridFakeSheets(headers=_headers(20), column_count=20)
    plan = run_sheet_setup(_RunConfig(), sheets_override=service)

    assert plan["grid"]["current_column_count"] == 20
    assert plan["writes"][0]["column_index"] == 20
    assert "Tracks!A2:T" in service.read_ranges
    assert "Tracks!A2:AA" not in service.read_ranges
    out = capsys.readouterr().out
    assert "Dropdowns (installed by apply in the same atomic batch)" in out
    # The new user columns do not exist on this narrow grid yet, so they are known-missing rules.
    assert "User Genre: U2:U [missing]" in out


def test_already_expanded_grid_writes_headers_without_an_append_request(tmp_path):
    service = GridFakeSheets(headers=_headers(27), column_count=35)
    plan = _build_plan(service)
    assert plan["grid"]["columns_to_append"] == 0

    result = _apply(service, plan, tmp_path)

    assert result["applied"] is True
    assert result["status"] == "completed"
    assert len(service.batch_update_calls) == 1
    assert [list(request) for request in service.batch_update_calls[0]] == [
        ["updateCells"],
        ["setDataValidation"],
        ["setDataValidation"],
    ]
    assert service.column_count == 35
    assert service.headers[27:35] == list(MANUAL_HEADERS)


def test_partially_installed_and_reordered_headers_are_completed_in_place(tmp_path):
    headers = _headers(29)
    headers[4] = USER_GENRE_HEADER
    headers[28] = USER_SUBGENRE_HEADER
    service = GridFakeSheets(headers=headers, column_count=29)
    plan = _build_plan(service)
    assert [w["column_index"] for w in plan["writes"]] == [29, 30, 31, 32, 33, 34]
    assert USER_GENRE_HEADER not in plan["missing_headers"]

    result = _apply(service, plan, tmp_path)

    assert result["applied"] is True
    assert service.headers[4] == USER_GENRE_HEADER
    assert service.headers[28] == USER_SUBGENRE_HEADER
    assert service.headers[29:35] == [
        name for name in MANUAL_HEADERS if name not in (USER_GENRE_HEADER, USER_SUBGENRE_HEADER)
    ]
    assert service.batch_update_calls[0][0]["appendDimension"]["length"] == 6


# ---------------------------------------------------------------------------------------------
# In-grid target checks: values, formulas, duplicates
# ---------------------------------------------------------------------------------------------

def test_in_grid_blank_header_with_data_below_is_refused_before_any_write(tmp_path):
    # 27 occupied headers on a 28-column grid: AB (index 27) exists but has no header yet.
    service = GridFakeSheets(headers=_headers(27), column_count=28)
    plan = _build_plan(service)  # preview sees no data rows yet
    assert plan["hold_count"] == 0
    assert plan["writes"][0]["in_current_grid"] is True
    service.cells[(1, 27)] = "manual data added after the preview"  # Tracks!AB2

    result = _apply(service, plan, tmp_path)

    assert result["applied"] is False
    assert result["refused"] == "target_not_empty"
    assert result["observed_rows"] == [2]
    assert service.batch_update_calls == []
    assert len(service.headers) == 27  # no header was written


def test_in_grid_blank_header_with_a_formula_below_is_refused(tmp_path):
    service = GridFakeSheets(headers=_headers(27), column_count=28)
    plan = _build_plan(service)
    service.cells[(9, 27)] = "=SUM(A2:A9)"  # Tracks!AB10, hidden by the default formatted render

    result = _apply(service, plan, tmp_path)

    assert result["applied"] is False
    assert result["refused"] == "target_not_empty"
    assert result["observed_rows"] == [10]
    assert service.batch_update_calls == []
    # The precondition read used FORMULA so a computed blank could not masquerade as empty.
    assert "FORMULA" in service.read_render_options


def test_duplicate_owned_headers_still_hold_and_never_write(tmp_path):
    headers = _headers(27)
    headers[3] = USER_SUBGENRE_HEADER
    headers[6] = USER_SUBGENRE_HEADER
    service = GridFakeSheets(headers=headers, column_count=27)
    plan = _build_plan(service)
    assert any(hold["action"] == "duplicate_header" for hold in plan["holds"])

    result = _apply(service, plan, tmp_path)

    assert result["applied"] is False
    assert result["refused"] == "preview_has_holds"
    assert service.batch_update_calls == []


def test_missing_numeric_sheet_id_is_refused(tmp_path):
    service = GridFakeSheets(headers=_headers(27), column_count=27, sheet_id=-1)
    plan = _build_plan(service)
    assert plan["sheet_id_ok"] is False

    result = _apply(service, plan, tmp_path)

    assert result["applied"] is False
    assert result["refused"] == "preview_has_holds"
    assert service.batch_update_calls == []


# ---------------------------------------------------------------------------------------------
# Stale state, genuine errors and outcomes
# ---------------------------------------------------------------------------------------------

def test_stale_fingerprint_is_rejected_even_if_the_header_texts_are_unchanged(tmp_path):
    service = GridFakeSheets(headers=_headers(27), column_count=27)
    plan = _build_plan(service)

    result = _apply(service, plan, tmp_path, approval_hash="0" * 64)

    assert result["applied"] is False
    assert result["refused"] == "approval_hash_mismatch"
    assert service.batch_update_calls == []


def test_grid_expanded_externally_after_preview_is_stale(tmp_path):
    service = GridFakeSheets(headers=_headers(27), column_count=27)
    plan = _build_plan(service)
    service.column_count = 40  # user or another tool expanded the grid after the preview

    result = _apply(service, plan, tmp_path)

    assert result["applied"] is False
    assert result["refused"] == "stale_preview"
    assert service.batch_update_calls == []


def test_header_changed_after_preview_is_stale(tmp_path):
    service = GridFakeSheets(headers=_headers(27), column_count=27)
    plan = _build_plan(service)
    service.headers[2] = "Intervening edit"

    result = _apply(service, plan, tmp_path)

    assert result["applied"] is False
    assert result["refused"] == "stale_preview"
    assert service.batch_update_calls == []


def test_genuine_metadata_read_error_is_not_treated_as_empty(tmp_path):
    service = GridFakeSheets(headers=_headers(27), column_count=27)
    plan = _build_plan(service)
    service.fail_metadata = True

    result = _apply(service, plan, tmp_path)

    assert result["applied"] is False
    assert result["refused"] == "metadata_read_failed"
    assert "503" in result["detail"]
    assert service.batch_update_calls == []


def test_genuine_header_read_error_is_reported_as_a_read_failure(tmp_path):
    service = GridFakeSheets(headers=_headers(27), column_count=27)
    plan = _build_plan(service)
    service.fail_header_read = True

    result = _apply(service, plan, tmp_path)

    assert result["applied"] is False
    assert result["refused"] == "header_read_failed"
    assert service.batch_update_calls == []


def test_rejected_batch_update_is_refused_and_nothing_is_written(tmp_path):
    service = GridFakeSheets(headers=_headers(27), column_count=27)
    plan = _build_plan(service)
    service.fail_batch = FakeHttpError(400, "Invalid requests[1].updateCells: range")

    result = _apply(service, plan, tmp_path)

    assert result["applied"] is False
    assert result["refused"] == "batch_update_rejected"
    assert result["status"] == "refused"
    assert service.column_count == 27
    assert service.headers[27:35] == []
    journal = (tmp_path / "setup.jsonl").read_text(encoding="utf-8").splitlines()
    import json as _json

    events = [_json.loads(line)["event"] for line in journal]
    assert "batch_intended" in events
    assert "batch_failed" in events


def test_ambiguous_transport_failure_is_reported_as_unknown_not_success(tmp_path):
    service = GridFakeSheets(headers=_headers(27), column_count=27)
    plan = _build_plan(service)
    service.fail_batch = TimeoutError("connection reset while writing")

    result = _apply(service, plan, tmp_path)

    assert result["applied"] is False
    assert result["refused"] == "batch_update_unknown"
    assert result["status"] == "unknown"


def test_read_back_mismatch_is_partial_and_not_reported_successful(tmp_path):
    service = GridFakeSheets(headers=_headers(27), column_count=27)
    plan = _build_plan(service)
    service.drop_headers_after_apply = [31]

    result = _apply(service, plan, tmp_path)

    assert result["applied"] is False
    assert result["status"] == "partial"
    assert result["refused"] == "readback_mismatch"
    assert result["observed"]["missing"] == [MANUAL_HEADERS[4]]


def test_read_back_requires_the_header_at_the_exact_planned_column(tmp_path):
    service = GridFakeSheets(headers=_headers(27), column_count=27)
    plan = _build_plan(service)
    # Simulate a concurrent edit moving a written header to a different column: presence-only
    # verification would pass, exact-column verification must not.
    service.swap_headers_after_apply = (28, 26)

    result = _apply(service, plan, tmp_path)

    assert result["applied"] is False
    assert result["status"] == "partial"
    assert result["refused"] == "readback_mismatch"
    assert result["observed"]["missing"] == [MANUAL_HEADERS[1]]
    assert result["observed"]["prior_headers_unchanged"] is False


def test_read_back_error_after_a_successful_batch_is_unknown(tmp_path):
    service = GridFakeSheets(headers=_headers(27), column_count=27)
    plan = _build_plan(service)
    service.fail_readback = True

    result = _apply(service, plan, tmp_path)

    assert result["applied"] is False
    assert result["status"] == "unknown"
    assert result["refused"] == "readback_failed"


# ---------------------------------------------------------------------------------------------
# Idempotence, preview-after-success and disabled gates
# ---------------------------------------------------------------------------------------------

def test_apply_is_idempotent_and_repeat_preview_is_a_clean_no_op(tmp_path):
    service = GridFakeSheets(headers=_headers(27), column_count=27)
    plan = _build_plan(service)
    assert _apply(service, plan, tmp_path)["applied"] is True
    batch_calls = len(service.batch_update_calls)

    again = _build_plan(service)
    assert again["headers_present"] == list(MANUAL_HEADERS)
    assert again["missing_headers"] == []
    assert again["holds"] == []
    assert again["writes"] == []
    assert again["already_set_up"] is True
    assert again["grid"]["current_column_count"] == 35

    repeat = _apply(service, again, tmp_path / "repeat")
    assert repeat["applied"] is True
    assert repeat["already_applied"] is True
    assert repeat["writes"] == 0
    assert len(service.batch_update_calls) == batch_calls
    assert service.value_write_calls == []


@pytest.mark.parametrize("enabled,dry_run", [(False, False), (True, True)])
def test_write_gates_still_refuse_and_never_issue_a_batch(tmp_path, enabled, dry_run):
    service = GridFakeSheets(headers=_headers(27), column_count=27)
    plan = _build_plan(service)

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


def test_journal_required_before_any_batch(tmp_path):
    service = GridFakeSheets(headers=_headers(27), column_count=27)
    plan = _build_plan(service)

    result = apply_sheet_setup(
        service,
        _Config(),
        plan,
        approval_hash=plan["fingerprint"],
        journal_path="",
        allow_writes=True,
    )

    assert result["refused"] == "journal_required"
    assert service.batch_update_calls == []


# ---------------------------------------------------------------------------------------------
# Dropdown preview (not installed by this hotfix)
# ---------------------------------------------------------------------------------------------

def test_preview_shows_exact_one_of_list_ranges_derived_from_header_lookup():
    service = GridFakeSheets(headers=_headers(27), column_count=27)
    plan = _build_plan(service)
    preview = plan["validation_preview"]
    assert preview["installed_by_apply"] is True
    assert "flat ONE_OF_LIST" in preview["scope"]
    by_header = {request["header"]: request for request in preview["requests"]}
    genre = by_header[USER_GENRE_HEADER]
    subgenre = by_header[USER_SUBGENRE_HEADER]
    # Columns are derived from the resolved header positions (AB=27, AF=31), never hardcoded.
    assert genre["column_index"] == plan["columns_would_be"][USER_GENRE_HEADER]
    assert subgenre["column_index"] == plan["columns_would_be"][USER_SUBGENRE_HEADER]
    assert genre["a1_range"] == f"'{TAB}'!AB2:AB"
    assert subgenre["a1_range"] == f"'{TAB}'!AF2:AF"
    assert genre["condition"] == "ONE_OF_LIST"
    assert subgenre["condition"] == "ONE_OF_LIST"
    from musicvault.core.genre import SUBGENRE_PARENT

    assert set(genre["values"]) == {parent for parent in SUBGENRE_PARENT.values() if parent}
    assert set(subgenre["values"]) == set(SUBGENRE_PARENT)
    assert genre["strict"] is True and subgenre["strict"] is True


def test_apply_installs_both_user_dropdowns_when_headers_are_written(tmp_path):
    service = GridFakeSheets(headers=_headers(27), column_count=27)
    plan = _build_plan(service)
    result = _apply(service, plan, tmp_path)
    assert result["applied"] is True
    assert result["validation_installed"] is True
    assert len(service.validations) == 2
    assert {spec["range"]["startColumnIndex"] for spec in service.validations} == {27, 31}


# ---------------------------------------------------------------------------------------------
# Command exit status
# ---------------------------------------------------------------------------------------------

def test_run_sheet_setup_applies_through_the_real_command_path(tmp_path, capsys):
    """The command function (not only the core function) must preview, apply and verify."""
    from musicvault.cli.commands import run_sheet_setup

    class _RunConfig:
        sheet_id = SPREADSHEET_ID
        dry_run = False

        def known_secrets(self):
            return []

        def get_bool(self, key, default=False):
            return True if key == "SHEET_SETUP_APPLY_ENABLED" else default

    service = GridFakeSheets(headers=_headers(27), column_count=27)
    preview = run_sheet_setup(_RunConfig(), sheets_override=service)
    result = run_sheet_setup(
        _RunConfig(),
        apply=True,
        approval_hash=preview["fingerprint"],
        journal_path=tmp_path / "setup.jsonl",
        sheets_override=service,
    )

    assert result["apply"]["applied"] is True
    assert result["apply"]["status"] == "completed"
    assert service.headers[27:35] == list(MANUAL_HEADERS)
    out = capsys.readouterr().out
    assert "Setup status: completed" in out
    assert "Dropdown rules written/verified: 2 / True" in out

    refused = run_sheet_setup(
        _RunConfig(),
        apply=True,
        approval_hash="0" * 64,
        journal_path=tmp_path / "refused.jsonl",
        sheets_override=service,
    )
    assert refused["apply"]["applied"] is False
    assert refused["apply"]["refused"] == "approval_hash_mismatch"


@pytest.mark.parametrize(
    "payload,expected_rc",
    [
        ({"applied": False, "refused": "target_read_failed", "detail": "HTTP 400"}, 1),
        ({"applied": False, "status": "partial", "refused": "readback_mismatch"}, 1),
        ({"applied": True, "status": "completed"}, 0),
    ],
)
def test_cli_returns_nonzero_for_a_refused_apply_and_zero_for_success(
    monkeypatch, tmp_path, payload, expected_rc
):
    from musicvault.__main__ import main as cli_main

    response = {"plan": {"fingerprint": "abc"}, "apply": payload}
    monkeypatch.setattr("musicvault.__main__.run_sheet_setup", lambda *a, **k: response)
    rc = cli_main(
        [
            "sheet-setup",
            "--apply",
            "--approval-hash",
            "abc",
            "--journal",
            str(tmp_path / "setup.jsonl"),
        ]
    )
    assert rc == expected_rc
