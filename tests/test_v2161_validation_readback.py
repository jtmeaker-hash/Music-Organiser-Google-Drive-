"""v2.1.6.1: bounded, full-coverage dropdown read-back after the live amplification failure.

Live v2.1.6 wrote both dropdown columns but could not verify them: a single ``includeGridData``
response for a 3,099-row column carried the same 57-value rule on every row, compressed to
131,072 bytes, and decoded to 14,473,125 bytes. httplib2's decompression guard (amplification
ratio 100 above a 10 MiB floor) rejected it, so the journal recorded ``outcome=unknown``.

These tests use the real installed httplib2 guard through a controlled gzip transport and a
realistic 35-column / 3,100-row grid, so the failure is reproduced rather than asserted by a
mock of the final result. No network, credentials or real spreadsheet identifiers are used.
"""
from __future__ import annotations

import gzip
import json
import math
import re
import urllib.parse

import httplib2
import pytest
from httplib2.decode import DecodeLimitError, DecodeRatioError

from musicvault import __version__ as package_version
from musicvault.core.genre import SUBGENRE_PARENT
from musicvault.core.sheet_setup import (
    MANUAL_HEADERS,
    SHEET_SETUP_VERSION,
    USER_GENRE_HEADER,
    USER_SUBGENRE_HEADER,
    plan_sheet_setup,
    read_validation_states,
)
from musicvault.services.read_only import controlled_sheets_request, read_only_request
from musicvault.services.sheets import ControlledSheetsService, SheetsService

SPREADSHEET_ID = "fake-spreadsheet"
TAB = "Tracks"
ROWS = 3100
GRID_COLUMNS = 35
GENRE_COL = 27
SUBGENRE_COL = 31
GENRE_VALUES = sorted({p for p in SUBGENRE_PARENT.values() if p})
SUBGENRE_VALUES = sorted(SUBGENRE_PARENT)
EXPECTED_ROWS = ROWS - 1


class TransportHttpError(Exception):
    """A rejected/transient API read, shaped like googleapiclient's HttpError."""

    def __init__(self, status: int, message: str):
        self.status = status
        self.resp = None
        super().__init__(f"HTTP {status}: {message}")


def _col_index(letters: str) -> int:
    index = 0
    for ch in letters:
        index = index * 26 + (ord(ch) - 64)
    return index - 1


def _rule(values, *, condition="ONE_OF_LIST", strict=True, show_custom_ui=True):
    return {
        "condition": {
            "type": condition,
            "values": [{"userEnteredValue": value} for value in values],
        },
        "strict": strict,
        "showCustomUi": show_custom_ui,
    }


def _manual_headers(total: int = GRID_COLUMNS):
    headers = [""] * total
    headers[0] = "Title"
    headers[1] = "Artist"
    headers[14] = "Drive ID"
    for offset, name in enumerate(MANUAL_HEADERS, GENRE_COL):
        headers[offset] = name
    return headers


_MISSING = object()


class GuardedGzipSheetsTransport:
    """A controlled transport that applies httplib2's real decompression guard.

    It serves ``spreadsheets.get`` responses for the requested A1 range and never permits a
    mutation, so any write attempted through this service would fail the test.
    """

    def __init__(
        self,
        *,
        column_rules,
        row_count: int = ROWS,
        column_count: int = GRID_COLUMNS,
        sheet_id: int = 1558168369,
        row_overrides=None,
        omit_trailing_rows: int = 0,
        fail_after_row=None,
        decode_guard_rows=None,
        shift_start_row: int = 0,
    ):
        self.column_rules = dict(column_rules)
        self.row_count = int(row_count)
        self.column_count = int(column_count)
        self.sheet_id = int(sheet_id)
        self.row_overrides = dict(row_overrides or {})
        self.omit_trailing_rows = int(omit_trailing_rows)
        self.fail_after_row = fail_after_row
        self.decode_guard_rows = decode_guard_rows
        self.shift_start_row = int(shift_start_row)
        self.calls = []
        self.spans = []
        self.methods = []

    def metadata(self):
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

    def _rule_for(self, column: int, row: int):
        override = self.row_overrides.get((column, row), _MISSING)
        if override is not _MISSING:
            return override
        return self.column_rules.get(column)

    def request(self, uri, method="GET", body=None, headers=None, redirections=5, connection_type=None):
        self.methods.append(str(method).upper())
        if str(method).upper() != "GET":
            raise AssertionError(f"read-only verification sent {method}")
        parsed = urllib.parse.urlsplit(uri)
        assert parsed.netloc == "sheets.googleapis.com", parsed.netloc
        query = urllib.parse.parse_qs(parsed.query)
        ranges = query.get("ranges") or []
        assert ranges, f"no ranges in {uri}"
        match = re.search(r"!([A-Z]+)(\d+):([A-Z]+)(\d+)$", ranges[0])
        assert match, ranges[0]
        start_row, end_row = int(match.group(2)), int(match.group(4))
        column = _col_index(match.group(1))
        self.calls.append(uri)
        self.spans.append((column, start_row, end_row))

        if self.fail_after_row is not None and start_row > self.fail_after_row:
            raise TransportHttpError(503, "The service is currently unavailable.")
        if self.decode_guard_rows is not None and (end_row - start_row + 1) > self.decode_guard_rows:
            raise DecodeRatioError(
                f"Amplification ratio 170.0 ({end_row - start_row + 1} rows) exceeds limit 100"
            )

        rows = []
        for row in range(start_row, end_row + 1):
            rule = self._rule_for(column, row)
            rows.append({"values": [{"dataValidation": rule}]} if rule is not None else {})
        if self.omit_trailing_rows:
            rows = rows[: max(0, len(rows) - self.omit_trailing_rows)]
        payload = {
            "sheets": [
                {
                    "data": [
                        {
                            "startRow": start_row - 1 + self.shift_start_row,
                            "startColumn": column,
                            "rowData": rows,
                        }
                    ]
                }
            ]
        }
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        compressed = gzip.compress(raw, 6)
        response = httplib2.Response(
            {
                "status": 200,
                "content-encoding": "gzip",
                "content-type": "application/json",
            }
        )
        content = httplib2._decompressContent(response, compressed, {})
        return response, content


def _states(service, transport):
    return read_validation_states(service, SPREADSHEET_ID, transport.metadata(), _manual_headers())


def _plan(service, transport):
    states = _states(service, transport)
    return plan_sheet_setup(
        spreadsheet_id=SPREADSHEET_ID,
        metadata=transport.metadata(),
        headers=_manual_headers(),
        data_rows=[],
        validation_states=states["states"],
        validation_error=states["error"],
    )


# ---------------------------------------------------------------------------------------------
# Root-cause reproduction: the real guard rejects the whole-column read
# ---------------------------------------------------------------------------------------------

def test_the_live_whole_column_read_is_rejected_by_the_real_httplib2_guard():
    # Sized from the reported live response (14,473,125 bytes decoded from 131,072 compressed).
    long_values = [
        f"Synthetic Subgenre Collection {i:02d} - Extended Descriptive Name" for i in range(57)
    ]
    transport = GuardedGzipSheetsTransport(column_rules={SUBGENRE_COL: _rule(long_values)})
    service = SheetsService(http=transport)

    with pytest.raises((DecodeRatioError, DecodeLimitError)) as info:
        service.read_data_validation_span(
            SPREADSHEET_ID, TAB, f"'{TAB}'!AF2:AF{ROWS}"
        )

    message = str(info.value)
    assert "Amplification ratio" in message or "hard limit" in message
    assert transport.spans == [(SUBGENRE_COL, 2, ROWS)]


def test_a_bounded_chunk_under_the_guard_floor_reads_the_same_rule():
    long_values = [
        f"Synthetic Subgenre Collection {i:02d} - Extended Descriptive Name" for i in range(57)
    ]
    transport = GuardedGzipSheetsTransport(column_rules={SUBGENRE_COL: _rule(long_values)})
    service = SheetsService(http=transport)

    span = service.read_data_validation_span(
        SPREADSHEET_ID, TAB, f"'{TAB}'!AF2:AF501"
    )

    assert span["start_row"] == 1
    assert span["start_column"] == SUBGENRE_COL
    assert span["rows_returned"] == 500
    assert span["rows"][0]["row"] == 2 and span["rows"][-1]["row"] == 501
    assert span["rows"][0]["rule"]["condition"]["values"][0]["userEnteredValue"] == long_values[0]


# ---------------------------------------------------------------------------------------------
# Full coverage on both service paths
# ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("service_class", [SheetsService, ControlledSheetsService])
def test_both_service_paths_verify_every_row_of_a_3100_row_grid(service_class):
    transport = GuardedGzipSheetsTransport(
        column_rules={
            GENRE_COL: _rule(GENRE_VALUES),
            SUBGENRE_COL: _rule(SUBGENRE_VALUES),
        }
    )
    service = service_class(http=transport)

    states = _states(service, transport)

    assert states["error"] == ""
    for header in (USER_GENRE_HEADER, USER_SUBGENRE_HEADER):
        entry = states["states"][header]
        assert entry["state"] == "already_installed", entry
        assert entry["rows_expected"] == EXPECTED_ROWS
        assert entry["rows_verified"] == EXPECTED_ROWS
        assert entry["rows_with_expected_rule"] == EXPECTED_ROWS
        assert entry["rows_without_rule"] == 0
        assert entry["rows_with_other_rule"] == 0
        assert entry["chunks"] == math.ceil(EXPECTED_ROWS / 500)
        assert entry["error_category"] == ""

    # Every data row was requested exactly once per column, contiguously, ending at row 3100.
    for column in (GENRE_COL, SUBGENRE_COL):
        spans = sorted((start, end) for col, start, end in transport.spans if col == column)
        assert spans[0][0] == 2
        assert spans[-1][1] == ROWS
        assert sum(end - start + 1 for start, end in spans) == EXPECTED_ROWS
        for (_, previous_end), (next_start, _) in zip(spans, spans[1:]):
            assert next_start == previous_end + 1
    assert set(transport.methods) == {"GET"}

    plan = _plan(service, transport)
    assert plan["hold_count"] == 0
    assert plan["missing_headers"] == []
    assert plan["grid"]["current_column_count"] == GRID_COLUMNS
    assert plan["grid"]["columns_to_append"] == 0
    assert plan["validation_setup_complete"] is True
    assert plan["already_set_up"] is True and plan["no_op"] is True
    assert plan["apply_preview"]["operation_count"] == 0
    assert plan["apply_preview"]["requests"] == []
    for request in plan["validation_preview"]["requests"]:
        assert request["rows_verified"] == EXPECTED_ROWS
        assert request["state"] == "already_installed"


def test_an_empty_rule_column_is_missing_not_installed():
    transport = GuardedGzipSheetsTransport(column_rules={GENRE_COL: _rule(GENRE_VALUES)})
    service = SheetsService(http=transport)

    states = _states(service, transport)

    subgenre = states["states"][USER_SUBGENRE_HEADER]
    assert subgenre["state"] == "missing"
    assert subgenre["reason"] == "no_rule_on_any_data_row"
    assert subgenre["rows_with_expected_rule"] == 0
    plan = _plan(service, transport)
    assert plan["validation_setup_complete"] is False
    assert plan["hold_count"] == 0


# ---------------------------------------------------------------------------------------------
# Mixed, foreign and incomplete rules are never reported as installed
# ---------------------------------------------------------------------------------------------

def test_a_foreign_rule_in_the_middle_is_a_conflict_hold():
    transport = GuardedGzipSheetsTransport(
        column_rules={
            GENRE_COL: _rule(GENRE_VALUES),
            SUBGENRE_COL: _rule(SUBGENRE_VALUES),
        },
        row_overrides={(SUBGENRE_COL, 1500): _rule(["OnlyThisValue"])},
    )
    service = SheetsService(http=transport)

    states = _states(service, transport)
    entry = states["states"][USER_SUBGENRE_HEADER]

    assert entry["state"] == "different_rule"
    assert entry["reason"] == "foreign_rule_present"
    assert entry["rows_with_other_rule"] == 1
    assert entry["divergent_rows"] == [1500]
    assert entry["observed_rule"]["values"] == ["OnlyThisValue"]

    plan = _plan(service, transport)
    assert plan["validation_setup_complete"] is False
    assert plan["no_op"] is False
    assert any(
        hold["action"] == "validation_conflict"
        and hold["header"] == USER_SUBGENRE_HEADER
        for hold in plan["holds"]
    )
    # A foreign rule is never scheduled for overwrite.
    assert plan["apply_preview"]["requests"] == []


def test_a_rule_missing_on_the_last_row_is_incomplete_coverage():
    transport = GuardedGzipSheetsTransport(
        column_rules={
            GENRE_COL: _rule(GENRE_VALUES),
            SUBGENRE_COL: _rule(SUBGENRE_VALUES),
        },
        row_overrides={(SUBGENRE_COL, ROWS): None},
    )
    service = SheetsService(http=transport)

    states = _states(service, transport)
    entry = states["states"][USER_SUBGENRE_HEADER]

    assert entry["state"] == "incomplete_coverage"
    assert entry["rows_with_expected_rule"] == EXPECTED_ROWS - 1
    assert entry["rows_without_rule"] == 1
    assert entry["divergent_rows"] == [ROWS]

    plan = _plan(service, transport)
    assert plan["validation_setup_complete"] is False
    assert any(
        hold["action"] == "validation_incomplete_coverage"
        and hold["header"] == USER_SUBGENRE_HEADER
        for hold in plan["holds"]
    )
    assert plan["apply_preview"]["requests"] == []


def test_row_data_omitted_by_the_api_is_never_counted_as_verified():
    transport = GuardedGzipSheetsTransport(
        column_rules={
            GENRE_COL: _rule(GENRE_VALUES),
            SUBGENRE_COL: _rule(SUBGENRE_VALUES),
        },
        omit_trailing_rows=10,
    )
    service = SheetsService(http=transport)

    entry = _states(service, transport)["states"][USER_SUBGENRE_HEADER]

    assert entry["state"] == "incomplete_coverage"
    assert entry["rows_without_rule"] == 10 * entry["chunks"]
    assert entry["rows_with_expected_rule"] < EXPECTED_ROWS
    assert entry["state"] != "already_installed"


def test_response_offsets_that_do_not_match_the_request_are_rejected():
    transport = GuardedGzipSheetsTransport(
        column_rules={SUBGENRE_COL: _rule(SUBGENRE_VALUES)},
        shift_start_row=-1,
    )
    service = SheetsService(http=transport)

    entry = _states(service, transport)["states"][USER_SUBGENRE_HEADER]

    assert entry["state"] == "unknown"
    assert entry["error_category"] == "unexpected_span_offsets"
    assert entry["rows_with_expected_rule"] == 0
    plan = _plan(service, transport)
    assert any(
        hold["action"] == "validation_readback_unavailable"
        and hold["header"] == USER_SUBGENRE_HEADER
        for hold in plan["holds"]
    )


# ---------------------------------------------------------------------------------------------
# Read failures stay unknown; the bounded retry budget is finite
# ---------------------------------------------------------------------------------------------

def test_a_chunk_failure_leaves_the_column_unknown_and_never_installed():
    transport = GuardedGzipSheetsTransport(
        column_rules={
            GENRE_COL: _rule(GENRE_VALUES),
            SUBGENRE_COL: _rule(SUBGENRE_VALUES),
        },
        fail_after_row=1500,
    )
    service = SheetsService(http=transport)

    states = _states(service, transport)
    entry = states["states"][USER_SUBGENRE_HEADER]

    assert states["error"] == "validation_read_failed"
    assert entry["state"] == "unknown"
    assert entry["error_category"] == "read_error"
    assert entry["rows_verified"] == 1500
    assert entry["rows_with_expected_rule"] == 1500

    plan = _plan(service, transport)
    assert plan["validation_setup_complete"] is False
    assert any(
        hold["action"] == "validation_readback_unavailable"
        and hold["header"] == USER_SUBGENRE_HEADER
        for hold in plan["holds"]
    )


def test_a_chunk_that_still_exceeds_the_ratio_guard_is_subdivided_not_bypassed():
    transport = GuardedGzipSheetsTransport(
        column_rules={SUBGENRE_COL: _rule(SUBGENRE_VALUES)},
        decode_guard_rows=200,
        row_count=501,
    )
    service = SheetsService(http=transport)

    span_requests = []
    original_request = transport.request

    def recording_request(uri, *args, **kwargs):
        span_requests.append(uri)
        return original_request(uri, *args, **kwargs)

    transport.request = recording_request
    entry = _states(service, transport)["states"][USER_SUBGENRE_HEADER]

    # 500 -> 250 -> 125 rows: the third, smaller request is the one that succeeds.
    assert entry["state"] == "already_installed"
    assert entry["chunks"] >= 1
    assert entry["requests"] >= 3
    subgenre_spans = [span for span in transport.spans if span[0] == SUBGENRE_COL]
    assert len(subgenre_spans) == entry["requests"]


def test_repeated_decode_limit_failures_stay_held_within_a_finite_budget():
    transport = GuardedGzipSheetsTransport(
        column_rules={
            GENRE_COL: _rule(GENRE_VALUES),
            SUBGENRE_COL: _rule(SUBGENRE_VALUES),
        },
        decode_guard_rows=200,
    )
    service = SheetsService(http=transport)

    states = _states(service, transport)
    entry = states["states"][USER_GENRE_HEADER]

    assert states["error"] == "validation_read_failed"
    assert entry["state"] == "unknown"
    assert entry["reason"] == "validation_read_limit_exceeded"
    assert entry["error_category"] == "decode_limit_exceeded"
    # Finite: the shared budget is spent, not retried forever.
    assert sum(item["requests"] for item in states["states"].values()) <= 40
    assert max(end - start + 1 for _, start, end in transport.spans) <= 500

    plan = _plan(service, transport)
    assert plan["validation_setup_complete"] is False
    assert plan["apply_preview"]["operation_count"] == 0
    assert any(
        hold["action"] == "validation_readback_unavailable"
        and hold["error_category"] == "decode_limit_exceeded"
        for hold in plan["holds"]
    )


def test_a_permanently_failing_transport_stops_at_the_minimum_chunk_size():
    transport = GuardedGzipSheetsTransport(
        column_rules={SUBGENRE_COL: _rule(SUBGENRE_VALUES)},
        decode_guard_rows=10,
    )
    service = SheetsService(http=transport)

    entry = _states(service, transport)["states"][USER_SUBGENRE_HEADER]

    assert entry["state"] == "unknown"
    assert entry["reason"] == "validation_read_limit_exceeded"
    # Halving stops at the 25-row floor; it never asks for a single-row storm of requests.
    assert min(end - start + 1 for _, start, end in transport.spans) == 25
    assert entry["requests"] <= 10


# ---------------------------------------------------------------------------------------------
# Read-only verification cannot write, and transport protections are unchanged
# ---------------------------------------------------------------------------------------------

def test_read_only_verification_issues_only_bounded_get_requests():
    transport = GuardedGzipSheetsTransport(
        column_rules={
            GENRE_COL: _rule(GENRE_VALUES),
            SUBGENRE_COL: _rule(SUBGENRE_VALUES),
        }
    )
    service = SheetsService(http=transport)

    _plan(service, transport)
    _plan(service, transport)

    assert set(transport.methods) == {"GET"}
    assert all("/v4/spreadsheets/" in uri for uri in transport.calls)
    assert all("includeGridData=true" in uri for uri in transport.calls)
    assert all("ranges=" in uri for uri in transport.calls)


def test_transport_security_is_unchanged_and_never_relaxed():
    with pytest.raises(RuntimeError):
        read_only_request(http=None, postproc=None, uri="https://sheets.googleapis.com/v4/spreadsheets/x", method="POST")
    with pytest.raises(RuntimeError):
        controlled_sheets_request(
            http=None,
            postproc=None,
            uri="https://www.googleapis.com/drive/v3/files/x",
            method="GET",
        )
    with pytest.raises(RuntimeError):
        controlled_sheets_request(
            http=None,
            postproc=None,
            uri="https://sheets.googleapis.com/v4/spreadsheets/x/values",
            method="DELETE",
        )
    # The guard is never raised by constructing the services (no decode_limit_* override).
    assert not hasattr(SheetsService, "decode_limit_ratio")
    assert not hasattr(ControlledSheetsService, "decode_limit_ratio")


def test_version_and_setup_fingerprint_version_are_the_hotfix():
    # The package version moves on with later releases; the sheet-setup contract version is the
    # hotfix's, so every v2.1.6.1 approval fingerprint stays valid across v2.1.7.
    def _parts(value: str):
        return tuple(int(part) for part in str(value).split("."))

    assert _parts(package_version) >= (2, 1, 6, 1)
    assert SHEET_SETUP_VERSION == "v2.1.6.1"
