"""Idempotent, preflighted setup of the additive manual-classification columns.

The owner's Tracks tab is never restructured. This module:

* reads the real numeric ``sheetId`` from spreadsheet metadata instead of using a placeholder;
* locates every owned header by its exact normalized text, so reordered or partially present
  columns are handled without assuming fixed positions;
* appends only the missing headers after the last occupied header column, never into a gap that may
  hold unrelated data, and refuses when the target column already contains values or formulas;
* checks for duplicate, ambiguous or overlapping owned headers and holds instead of guessing;
* records the prior header state, the exact A1 ranges, the required grid expansion and a rollback
  record in the preview;
* re-reads metadata, the header row and any in-grid target column before writing, reading only
  ranges that fit the current grid, and rejects a stale preview;
* applies the grid expansion, every header cell and the two flat ``ONE_OF_LIST`` validations for
  the user-owned columns in **one ordered, atomic** ``spreadsheets.batchUpdate``
  (``appendDimension`` first, then one ``updateCells``, then the missing ``setDataValidation``
  rules), and verifies grid dimensions, header text and the installed rules by read-back;
* reads the live validation rules of the two user columns first and never overwrites a different
  rule: a foreign rule or an unreadable rule is a hold/refusal, not a silent replacement;
* distinguishes completed, partial, refused and unknown outcomes, journals the intended and
  observed changes, and refuses an unverifiable write rather than reporting success;
* requires the exact preview digest, an explicit enable switch, ``DRY_RUN=false`` and a journal.

Planning performs no write. Applying writes only the missing header cells and the two user-owned
dropdown rules; it never writes data rows, formulas or unrelated columns, and it never moves files.
"""
from __future__ import annotations

import hashlib
import json
import os
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .genre import SUBGENRE_PARENT
from .subgenre_sync import (
    SUBGENRE_SOURCE_HEADER,
    SUGGESTED_SUBGENRE_HEADER,
    SUBGENRE_STATE_HEADER,
    USER_SUBGENRE_HEADER,
)

SHEET_SETUP_VERSION = "v2.2.0"
SHEET_SETUP_APPLY_ENABLED = "SHEET_SETUP_APPLY_ENABLED"
TRACKS_TAB = "Tracks"

from .camelot import CAMELOT_DROPDOWN_VALUES

USER_GENRE_HEADER = "User Genre"
SUGGESTED_GENRE_HEADER = "Suggested Genre"
GENRE_SOURCE_HEADER = "Genre Source"
GENRE_STATE_HEADER = "Genre Sync State"

# v2.2.0 key columns. ``User Key`` is the editable 24-value Camelot dropdown; the other three are
# machine-owned and distinguish unresolved / suggested / verified / conflict for the reviewer.
USER_KEY_HEADER = "User Key"
SUGGESTED_KEY_HEADER = "Suggested Key"
KEY_SOURCE_HEADER = "Key Source"
KEY_STATE_HEADER = "Key Sync State"

# User-owned columns are the only ones a user edits; engine columns are populated by a separately
# approved suggestion sync. Nothing here treats the legacy machine ``Genre``/``Subgenre`` as intent.
# Genre/subgenre manual columns keep their original contract and order. The v2.2.0 key columns are
# additive and installed after them, so an existing 8-column review layout is extended, never
# reordered.
MANUAL_HEADERS: tuple = (
    USER_GENRE_HEADER,
    SUGGESTED_GENRE_HEADER,
    GENRE_SOURCE_HEADER,
    GENRE_STATE_HEADER,
    USER_SUBGENRE_HEADER,
    SUGGESTED_SUBGENRE_HEADER,
    SUBGENRE_SOURCE_HEADER,
    SUBGENRE_STATE_HEADER,
)

KEY_MANUAL_HEADERS: tuple = (
    USER_KEY_HEADER,
    SUGGESTED_KEY_HEADER,
    KEY_SOURCE_HEADER,
    KEY_STATE_HEADER,
)

# Key columns are opt-in: adding four columns to a live 3,100-row sheet is a deliberate, reviewed
# step (`sheet-setup --key-columns`), never a side effect of an ordinary setup repair.
SETUP_HEADERS: tuple = MANUAL_HEADERS
SETUP_HEADERS_WITH_KEY: tuple = MANUAL_HEADERS + KEY_MANUAL_HEADERS

USER_OWNED_HEADERS = (USER_GENRE_HEADER, USER_SUBGENRE_HEADER)
USER_OWNED_HEADERS_WITH_KEY = (USER_GENRE_HEADER, USER_SUBGENRE_HEADER, USER_KEY_HEADER)

SETUP_LIMITATION = (
    "Google Sheets cannot enforce a dependent parent/subgenre dropdown natively. The flat "
    "ONE_OF_LIST validations assist entry only; the engine independently validates the pair and "
    "holds an incompatible selection."
)

DROPDOWN_SCOPE = (
    "sheet-setup apply installs three flat ONE_OF_LIST dropdowns (User Genre, User Subgenre and the "
    "24-value Camelot User Key) in the same ordered atomic batchUpdate as the header cells. A column "
    "that already carries a different rule is held and never overwritten. The dropdowns assist entry "
    "only; the engine still enforces parent/subgenre compatibility and independent key validation."
)

# Kept as an alias so existing callers/reports that import the older name keep working. The value
# now describes the installed scope rather than a blocker.
DROPDOWN_BLOCKER = DROPDOWN_SCOPE


def _norm(text: Any) -> str:
    return "".join(ch for ch in str(text or "").casefold() if ch.isalnum())


def _utc_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _digest(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _trim_trailing_blank(cells: Sequence[Any], width: Optional[int] = None) -> List[str]:
    """Pad to ``width`` when given, then drop only trailing blank cells (the API trims them)."""
    values = [str(cell if cell is not None else "") for cell in cells]
    if width is not None and width > len(values):
        values.extend([""] * (width - len(values)))
    while values and not values[-1].strip():
        values.pop()
    return values


def _safe_error(exc: BaseException, spreadsheet_id: str = "") -> str:
    """Error text safe for a journal/report: no spreadsheet identifier, bounded length."""
    text = " ".join(str(exc).split())
    if spreadsheet_id:
        text = text.replace(spreadsheet_id, "<spreadsheet>")
    return text[:400]


def _http_status(exc: BaseException) -> Optional[int]:
    """Return an HTTP status when the failure is a rejected request, else None (ambiguous)."""
    for candidate in (
        getattr(getattr(exc, "resp", None), "status", None),
        getattr(exc, "status", None),
    ):
        if isinstance(candidate, int) and not isinstance(candidate, bool):
            if 400 <= int(candidate) <= 599:
                return int(candidate)
    return None


def _setup_fingerprint(
    spreadsheet_id: str,
    sheet_id: Any,
    headers: Sequence[str],
    writes: Sequence[Dict[str, Any]],
    expansion: int,
    validation: Sequence[Dict[str, Any]] = (),
) -> str:
    """Digest of exactly what apply may write, including the dropdown value sets.

    A v2.1.5.1 fingerprint payload has no ``validation`` key, so an old approval can never
    authorise a validation write in this build.
    """
    return _digest(
        {
            "version": SHEET_SETUP_VERSION,
            "spreadsheet_id": str(spreadsheet_id or ""),
            "sheet_id": sheet_id,
            "headers": [str(h or "") for h in headers],
            "writes": [
                {
                    "range": w["range"],
                    "column_index": int(w["column_index"]),
                    "value": w["value"],
                }
                for w in writes
            ],
            "expansion": int(expansion),
            "validation": [
                {
                    "header": str(v["header"]),
                    "column_index": int(v["column_index"]),
                    "condition": "ONE_OF_LIST",
                    "start_row_index": 1,
                    "values_sha256": _digest(sorted(str(x) for x in v["values"])),
                }
                for v in validation
            ],
        }
    )


def column_letter(index: int) -> str:
    """0-based column index to spreadsheet letters."""
    if index < 0:
        raise ValueError("column index must be >= 0")
    letters = ""
    value = index + 1
    while value:
        value, rem = divmod(value - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def resolve_tracks_sheet_id(metadata: Dict[str, Any], tab_title: str = TRACKS_TAB) -> Dict[str, Any]:
    """Read the real numeric Tracks sheet id from spreadsheet metadata.

    A placeholder (``0``) is never returned as a usable id for a real spreadsheet unless the
    metadata itself reports it; if Tracks is missing or the id is not a non-negative integer the
    result is a hold.
    """
    for sheet in (metadata or {}).get("sheets", []) or []:
        props = sheet.get("properties") or {}
        if str(props.get("title") or "") != tab_title:
            continue
        raw = props.get("sheetId")
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
            return {
                "ok": False,
                "reason": "tracks_sheet_id_missing_or_invalid",
                "tab": tab_title,
                "raw": raw,
            }
        return {
            "ok": True,
            "sheet_id": int(raw),
            "tab": tab_title,
            "grid": dict(props.get("gridProperties") or {}),
        }
    return {"ok": False, "reason": "tracks_tab_not_found", "tab": tab_title, "raw": None}


def inspect_headers(
    headers: Sequence[Any],
    data_rows: Sequence[Sequence[Any]],
    setup_headers: Sequence[str] = SETUP_HEADERS,
) -> Dict[str, Any]:
    """Locate owned headers without assuming positions, and detect unsafe conditions."""
    normalized = [_norm(h) for h in headers]
    found: Dict[str, List[int]] = {}
    for name in setup_headers:
        key = _norm(name)
        found[name] = [i for i, label in enumerate(normalized) if label == key]

    issues: List[Dict[str, Any]] = []
    columns: Dict[str, int] = {}
    for name, positions in found.items():
        if len(positions) > 1:
            issues.append(
                {
                    "action": "duplicate_header",
                    "header": name,
                    "positions": positions,
                    "reason": "the owned header appears more than once; refusing to guess which is authoritative",
                }
            )
            continue
        if positions:
            columns[name] = positions[0]

    last_occupied = -1
    for index, label in enumerate(headers):
        if str(label or "").strip():
            last_occupied = index
    append_start = last_occupied + 1
    missing = [name for name in setup_headers if name not in columns]

    writes: List[Dict[str, Any]] = []
    cursor = append_start
    for name in missing:
        writes.append(
            {
                "header": name,
                "column_index": cursor,
                "range": f"'{TRACKS_TAB}'!{column_letter(cursor)}1",
                "value": name,
            }
        )
        cursor += 1

    data_below: List[Dict[str, Any]] = []
    widest = max([len(r) for r in data_rows] + [len(headers), cursor])
    for write in writes:
        col = int(write["column_index"])
        populated = [
            row_number
            for row_number, row in enumerate(data_rows, start=2)
            if col < len(row) and str(row[col] or "").strip()
        ]
        if populated:
            data_below.append(
                {
                    "header": write["header"],
                    "column_index": col,
                    "rows": populated[:10],
                    "count": len(populated),
                }
            )

    return {
        "headers": list(headers),
        "columns": columns,
        "missing_headers": missing,
        "duplicate_headers": {
            name: positions for name, positions in found.items() if len(positions) > 1
        },
        "issues": issues,
        "last_occupied_column_index": last_occupied,
        "append_start_index": append_start,
        "writes": writes,
        "required_end_column_index": max(cursor - 1, widest - 1, 0),
        "data_below_target_columns": data_below,
        "owned_headers_are_contiguous": not missing
        or writes[0]["column_index"] == last_occupied + 1,
    }


def build_validation_requests(sheet_id: int, include_key_columns: bool = False) -> Dict[str, Any]:
    """Flat native validations for the user-owned intent columns (numeric sheet id, not 0)."""
    if isinstance(sheet_id, bool) or not isinstance(sheet_id, int) or sheet_id < 0:
        raise ValueError("a real numeric Tracks sheet id is required")
    parents = sorted({p for p in SUBGENRE_PARENT.values() if p})
    subgenres = sorted(SUBGENRE_PARENT)
    requests = []
    pairs = [(USER_GENRE_HEADER, parents), (USER_SUBGENRE_HEADER, subgenres)]
    if include_key_columns:
        pairs.append((USER_KEY_HEADER, list(CAMELOT_DROPDOWN_VALUES)))
    for header, values in pairs:
        # The caller replaces the column index with the resolved one; this template is emitted with
        # an explicit range only when the header exists.
        requests.append(
            {
                "header": header,
                "condition": "ONE_OF_LIST",
                "values": values,
                "strict": True,
            }
        )
    return {
        "sheet_id": sheet_id,
        "requests": requests,
        "limitation": SETUP_LIMITATION,
    }


def build_data_validation_request(sheet_id: int, column_index: int, header: str) -> Dict[str, Any]:
    """Sheets API batchUpdate body for one user-owned column."""
    if header == USER_GENRE_HEADER:
        allowed = sorted({p for p in SUBGENRE_PARENT.values() if p})
    elif header == USER_SUBGENRE_HEADER:
        allowed = sorted(SUBGENRE_PARENT)
    elif header == USER_KEY_HEADER:
        allowed = list(CAMELOT_DROPDOWN_VALUES)
    else:
        raise ValueError(f"{header!r} is not a user-owned classification column")
    return {
        "setDataValidation": {
            "range": {
                "sheetId": int(sheet_id),
                "startRowIndex": 1,
                "startColumnIndex": int(column_index),
                "endColumnIndex": int(column_index) + 1,
            },
            "rule": {
                "condition": {
                    "type": "ONE_OF_LIST",
                    "values": [{"userEnteredValue": v} for v in allowed],
                },
                "showCustomUi": True,
                "strict": True,
            },
        }
    }


def _expected_validation_values(header: str) -> List[str]:
    if header == USER_GENRE_HEADER:
        return sorted({p for p in SUBGENRE_PARENT.values() if p})
    if header == USER_SUBGENRE_HEADER:
        return sorted(SUBGENRE_PARENT)
    if header == USER_KEY_HEADER:
        return list(CAMELOT_DROPDOWN_VALUES)
    raise ValueError(f"{header!r} is not a user-owned classification column")


def normalize_validation_rule(rule: Any) -> Optional[Dict[str, Any]]:
    """Normalise one Sheets ``dataValidation`` object for comparison and reporting."""
    if not isinstance(rule, dict) or not rule:
        return None
    condition = rule.get("condition") or {}
    values = sorted(
        {
            str((entry or {}).get("userEnteredValue") or "")
            for entry in (condition.get("values") or [])
            if str((entry or {}).get("userEnteredValue") or "")
        }
    )
    return {
        "condition": str(condition.get("type") or ""),
        "values": values,
        "strict": bool(rule.get("strict")),
        "show_custom_ui": bool(rule.get("showCustomUi")),
    }


def classify_validation_rule(rule: Any, header: str) -> str:
    """Classify a live rule as ``missing``, ``already_installed`` or ``different_rule``.

    Only an identical ONE_OF_LIST value set (and the same strict/custom-UI behaviour) counts as
    installed. Anything else is foreign state that must be reviewed, never overwritten.
    """
    observed = normalize_validation_rule(rule)
    if not observed or not observed["condition"]:
        return "missing"
    expected = _expected_validation_values(header)
    if (
        observed["condition"] == "ONE_OF_LIST"
        and observed["values"] == expected
        and observed["strict"]
        and observed["show_custom_ui"]
    ):
        return "already_installed"
    return "different_rule"


# --- Shared, full-coverage validation verification ------------------------------------------
#
# One response for a whole 3,099-row column repeats the same rule on every row. That compresses
# extremely well (the live v2.1.6 response was 14,473,125 bytes from 131,072 compressed bytes),
# and httplib2's decompression guard (amplification ratio 100 above a 10 MiB floor) rejected it.
# The fix reads bounded row chunks, each below that floor, and subdivides further only on that
# recognised decode error. The guard itself, its ratio and its absolute limits are never changed,
# and no read is retried forever: the request budget is finite.
VALIDATION_READ_CHUNK_ROWS = 500
VALIDATION_READ_MIN_CHUNK_ROWS = 25
VALIDATION_READ_MAX_REQUESTS = 40


class _ValidationReadBudgetExceeded(RuntimeError):
    """The bounded validation-read request budget is exhausted."""


class _ValidationReadBudget:
    def __init__(self, max_requests: int) -> None:
        self.remaining = max(0, int(max_requests))

    def spend(self) -> None:
        if self.remaining <= 0:
            raise _ValidationReadBudgetExceeded("validation read request budget exhausted")
        self.remaining -= 1


def _is_decode_limit_error(exc: BaseException) -> bool:
    """True for httplib2's decompression amplification/size guard (never worked around)."""
    return any(
        cls.__name__ in {"DecodeRatioError", "DecodeLimitError"} for cls in type(exc).__mro__
    )


def _expected_normalized_rule(header: str) -> Dict[str, Any]:
    return {
        "condition": "ONE_OF_LIST",
        "values": _expected_validation_values(header),
        "strict": True,
        "show_custom_ui": True,
    }


def _coverage_counts(observed: Dict[int, Any], header: str) -> Dict[str, Any]:
    """Count rows by rule outcome and keep only bounded, non-secret diagnostics."""
    expected = _expected_normalized_rule(header)
    with_expected = 0
    without_rule = 0
    with_other = 0
    divergent: List[int] = []
    fingerprints: Dict[str, int] = {}
    first_rule: Any = None
    first_foreign: Any = None
    for row_number in sorted(observed):
        rule = observed[row_number]
        normalized = normalize_validation_rule(rule)
        if not normalized or not normalized.get("condition"):
            without_rule += 1
            divergent.append(row_number)
            continue
        fingerprint = _digest(normalized)
        fingerprints[fingerprint] = fingerprints.get(fingerprint, 0) + 1
        if first_rule is None:
            first_rule = normalized
        if normalized == expected:
            with_expected += 1
        else:
            with_other += 1
            divergent.append(row_number)
            if first_foreign is None:
                first_foreign = normalized
    return {
        "rows_with_expected_rule": with_expected,
        "rows_without_rule": without_rule,
        "rows_with_other_rule": with_other,
        "distinct_rules": len(fingerprints),
        "divergent_rows": divergent[:10],
        "observed_rule": first_foreign or first_rule,
    }


def _read_failure(
    entry: Dict[str, Any],
    observed: Dict[int, Any],
    header: str,
    category: str,
    detail: str,
) -> Dict[str, Any]:
    entry.update(_coverage_counts(observed, header))
    limit = category == "decode_limit_exceeded"
    entry.update(
        {
            "state": "unknown",
            "error_category": category,
            "detail": detail,
            "reason": (
                "validation_read_limit_exceeded" if limit else "validation_read_failed"
            ),
        }
    )
    return entry


def _finish_validation_column(
    entry: Dict[str, Any], observed: Dict[int, Any], header: str
) -> Dict[str, Any]:
    counts = _coverage_counts(observed, header)
    entry.update(counts)
    total = int(entry["rows_expected"])
    if total == 0:
        entry.update({"state": "missing", "reason": "no_data_rows_to_carry_a_rule"})
    elif counts["rows_with_expected_rule"] == total:
        entry.update({"state": "already_installed", "reason": "rule_on_every_data_row"})
    elif counts["rows_without_rule"] == total:
        entry.update({"state": "missing", "reason": "no_rule_on_any_data_row"})
    elif counts["rows_with_other_rule"]:
        entry.update({"state": "different_rule", "reason": "foreign_rule_present"})
    else:
        entry.update(
            {
                "state": "incomplete_coverage",
                "reason": "rule_not_on_every_data_row",
            }
        )
    return entry


def _read_validation_column(
    service: Any,
    spreadsheet_id: str,
    header: str,
    column_index: int,
    row_count: int,
    budget: _ValidationReadBudget,
    chunk_rows: int,
    min_chunk_rows: int,
) -> Dict[str, Any]:
    """Read every data row of one column in bounded chunks and verify the exact rule."""
    letter = column_letter(int(column_index))
    entry: Dict[str, Any] = {
        "header": header,
        "column_index": int(column_index),
        "column_letter": letter,
        "a1_range": f"'{TRACKS_TAB}'!{letter}2:{letter}{int(row_count)}",
        "rows_expected": max(0, int(row_count) - 1),
        "rows_verified": 0,
        "chunks": 0,
        "requests": 0,
        "decode_errors": 0,
        "rows_returned": 0,
        "error_category": "",
        "detail": "",
    }
    observed: Dict[int, Any] = {}
    start = 2
    while start <= row_count:
        end = min(int(row_count), start + chunk_rows - 1)
        while True:
            try:
                budget.spend()
                entry["requests"] += 1
                span = service.read_data_validation_span(
                    spreadsheet_id, TRACKS_TAB, f"'{TRACKS_TAB}'!{letter}{start}:{letter}{end}"
                )
            except _ValidationReadBudgetExceeded:
                repeated_limit = bool(entry.get("decode_errors"))
                return _read_failure(
                    entry,
                    observed,
                    header,
                    "decode_limit_exceeded" if repeated_limit else "request_budget_exhausted",
                    (
                        "the bounded validation read stopped after "
                        f"{entry['requests']} requests; the response-size guard was still "
                        "refusing the reads"
                        if repeated_limit
                        else "the bounded validation-read request budget was exhausted"
                    ),
                )
            except Exception as exc:
                if _is_decode_limit_error(exc) and (end - start + 1) > min_chunk_rows:
                    # The transport refused this response size. Halve it; never raise the guard.
                    entry["decode_errors"] += 1
                    end = start + max(min_chunk_rows, (end - start + 1) // 2) - 1
                    continue
                category = (
                    "decode_limit_exceeded" if _is_decode_limit_error(exc) else "read_error"
                )
                return _read_failure(
                    entry, observed, header, category, _safe_error(exc, spreadsheet_id)
                )
            block_start = int(span.get("start_row", -1)) if isinstance(span, dict) else -1
            block_column = int(span.get("start_column", -1)) if isinstance(span, dict) else -1
            if block_start != start - 1 or block_column != int(column_index):
                return _read_failure(
                    entry,
                    observed,
                    header,
                    "unexpected_span_offsets",
                    f"the response started at row {block_start + 1}, column {block_column}; "
                    f"expected row {start}, column {int(column_index)}",
                )
            entry["chunks"] += 1
            returned = span.get("rows") or []
            entry["rows_returned"] += len(returned)
            for item in returned:
                row_number = int((item or {}).get("row") or 0)
                if start <= row_number <= end:
                    observed[row_number] = (item or {}).get("rule")
            # A row the API omitted carries no rule; it is never counted as verified.
            for row_number in range(start, end + 1):
                observed.setdefault(row_number, None)
            entry["rows_verified"] += end - start + 1
            break
        start = end + 1
    return _finish_validation_column(entry, observed, header)


def _verify_user_columns(
    service: Any,
    spreadsheet_id: str,
    user_columns: Dict[str, int],
    column_count: int,
    row_count: int,
    *,
    user_headers: Sequence[str] = USER_OWNED_HEADERS,
    chunk_rows: int = VALIDATION_READ_CHUNK_ROWS,
    min_chunk_rows: int = VALIDATION_READ_MIN_CHUNK_ROWS,
    max_requests: int = VALIDATION_READ_MAX_REQUESTS,
) -> Dict[str, Any]:
    """One implementation for preview, apply preconditions and post-apply read-back."""
    supports_span = hasattr(service, "read_data_validation_span")
    result: Dict[str, Any] = {
        "states": {},
        "error": "" if supports_span else "validation_readback_unavailable",
        "detail": "",
        "requests": 0,
        "error_categories": [],
    }
    budget = _ValidationReadBudget(max_requests)
    for header in user_headers:
        index = user_columns.get(header)
        if index is None:
            continue
        letter = column_letter(int(index))
        entry: Dict[str, Any] = {
            "header": header,
            "column_index": int(index),
            "column_letter": letter,
            "a1_range": f"'{TRACKS_TAB}'!{letter}2:{letter}",
            "rows_expected": max(0, int(row_count) - 1),
            "rows_verified": 0,
            "chunks": 0,
            "requests": 0,
        }
        if int(index) >= int(column_count):
            entry.update({"state": "missing", "reason": "column_does_not_exist_yet"})
        elif not supports_span:
            entry.update({"state": "unknown", "reason": "validation_readback_unavailable"})
        elif int(row_count) < 2:
            entry.update({"state": "missing", "reason": "no_data_rows_to_carry_a_rule"})
        else:
            entry = _read_validation_column(
                service,
                spreadsheet_id,
                header,
                int(index),
                int(row_count),
                budget,
                max(1, int(chunk_rows)),
                max(1, int(min_chunk_rows)),
            )
        result["states"][header] = entry
        if entry.get("state") == "unknown":
            result["error"] = (
                "validation_readback_unavailable"
                if entry.get("reason") == "validation_readback_unavailable"
                else "validation_read_failed"
            )
            result["detail"] = str(entry.get("detail") or "")
            if entry.get("error_category"):
                result["error_categories"].append(entry["error_category"])
    result["requests"] = max(0, int(max_requests) - budget.remaining)
    return result


def read_validation_states(
    service: Any,
    spreadsheet_id: str,
    metadata: Dict[str, Any],
    headers: Sequence[Any],
    *,
    include_key_columns: bool = False,
) -> Dict[str, Any]:
    """Read the live rule of each owned user column (bounded, in-grid, read-only).

    Returns ``{"states": {header: {...}}, "error": ""}``. Every data row is read; a service
    without ``read_data_validation_span`` yields ``unknown`` states with
    ``validation_readback_unavailable``, so callers can show the true state instead of pretending
    the preview knows it.
    """
    resolved = resolve_tracks_sheet_id(metadata)
    result: Dict[str, Any] = {"states": {}, "error": "", "detail": ""}
    if not resolved.get("ok"):
        result["error"] = "sheet_id_unavailable"
        return result
    grid = resolved.get("grid") or {}
    column_count = int(grid.get("columnCount") or 0)
    row_count = int(grid.get("rowCount") or 0)
    setup_headers = SETUP_HEADERS_WITH_KEY if include_key_columns else SETUP_HEADERS
    user_headers = USER_OWNED_HEADERS_WITH_KEY if include_key_columns else USER_OWNED_HEADERS
    columns = inspect_headers(headers, [], setup_headers=setup_headers)["columns"]
    user_columns = {
        header: int(columns[header]) for header in user_headers if header in columns
    }
    verified = _verify_user_columns(
        service, spreadsheet_id, user_columns, column_count, row_count, user_headers=user_headers
    )
    result["states"] = verified["states"]
    result["error"] = verified["error"]
    result["detail"] = verified["detail"]
    result["requests"] = verified["requests"]
    result["error_categories"] = verified["error_categories"]
    return result


def _validation_preview(
    columns_would_be: Dict[str, int],
    validation_states: Optional[Dict[str, Any]] = None,
    user_headers: Sequence[str] = USER_OWNED_HEADERS,
) -> Dict[str, Any]:
    """Exact ONE_OF_LIST targets derived from the resolved header positions.

    ``installed_by_apply`` is true: apply writes the missing rules in the same atomic batch. When a
    caller supplies ``validation_states`` (from :func:`read_validation_states`) each request
    carries its live ``state``; otherwise the state is ``unverified`` and apply re-reads before
    writing, so the preview never claims more than it knows.
    """
    requests: List[Dict[str, Any]] = []
    states = validation_states or {}
    for header in user_headers:
        if header not in columns_would_be:
            continue
        values = _expected_validation_values(header)
        index = int(columns_would_be[header])
        letter = column_letter(index)
        observed = states.get(header) or {}
        requests.append(
            {
                "header": header,
                "column_index": index,
                "column_letter": letter,
                "a1_range": f"'{TRACKS_TAB}'!{letter}2:{letter}",
                "grid_range": {
                    "startRowIndex": 1,
                    "startColumnIndex": index,
                    "endColumnIndex": index + 1,
                },
                "condition": "ONE_OF_LIST",
                "values": values,
                "strict": True,
                "show_custom_ui": True,
                "state": str(observed.get("state") or "unverified"),
                "state_detail": str(observed.get("reason") or observed.get("detail") or ""),
                "rows_expected": int(observed.get("rows_expected") or 0),
                "rows_verified": int(observed.get("rows_verified") or 0),
                "chunks": int(observed.get("chunks") or 0),
                "requests": int(observed.get("requests") or 0),
                "error_category": str(observed.get("error_category") or ""),
            }
        )
    return {
        "installed_by_apply": True,
        "scope": DROPDOWN_SCOPE,
        "blocker": DROPDOWN_SCOPE,
        "limitation": SETUP_LIMITATION,
        "read_error": str((states or {}).get("__error__") or ""),
        "requests": requests,
    }


def _apply_preview(
    writes: Sequence[Dict[str, Any]],
    expansion: int,
    append_start: int,
    validation_requests: Sequence[Dict[str, Any]] = (),
) -> Dict[str, Any]:
    """The exact ordered operations one atomic apply may send."""
    requests: List[Dict[str, Any]] = []
    if expansion:
        requests.append({"type": "appendDimension", "dimension": "COLUMNS", "length": expansion})
    if writes:
        start = int(writes[0]["column_index"])
        end = int(writes[-1]["column_index"])
        requests.append(
            {
                "type": "updateCells",
                "a1_range": f"'{TRACKS_TAB}'!{column_letter(start)}1:{column_letter(end)}1",
                "headers": [w["value"] for w in writes],
            }
        )
    for request in validation_requests:
        requests.append(
            {
                "type": "setDataValidation",
                "header": request["header"],
                "a1_range": request["a1_range"],
                "values_sha256": _digest(sorted(request["values"])),
            }
        )
    return {
        "atomic": True,
        "transport": "spreadsheets.batchUpdate",
        "operation_count": 1 if requests else 0,
        "append_after_column_index": append_start - 1 if append_start > 0 else None,
        "requests": requests,
        "writes_no_data_rows_formulas_formatting_or_unrelated_columns": True,
        "writes_missing_user_dropdowns": bool(validation_requests),
        "automatic_retry": False,
    }


def plan_sheet_setup(
    *,
    spreadsheet_id: str,
    metadata: Dict[str, Any],
    headers: Sequence[Any],
    data_rows: Sequence[Sequence[Any]],
    now: Optional[datetime] = None,
    validation_states: Optional[Dict[str, Any]] = None,
    validation_error: str = "",
    include_key_columns: bool = False,
) -> Dict[str, Any]:
    """Build a read-only setup preview for the additive manual-classification columns.

    ``validation_states`` is the optional result of :func:`read_validation_states`. When it is not
    supplied the preview still lists the exact rules but reports their state as ``unverified``;
    apply re-reads them before writing, so an unread preview can never overwrite a foreign rule.
    """
    resolved = resolve_tracks_sheet_id(metadata)
    setup_headers = SETUP_HEADERS_WITH_KEY if include_key_columns else SETUP_HEADERS
    user_headers = USER_OWNED_HEADERS_WITH_KEY if include_key_columns else USER_OWNED_HEADERS
    inspection = inspect_headers(headers, data_rows, setup_headers=setup_headers)
    grid = resolved.get("grid") or {}
    current_columns = int(grid.get("columnCount") or 0)

    holds: List[Dict[str, Any]] = list(inspection["issues"])
    if not resolved.get("ok"):
        holds.append(
            {
                "action": "sheet_id_unavailable",
                "reason": resolved.get("reason"),
                "detail": "read spreadsheet metadata and target the real numeric Tracks sheetId",
            }
        )
    if not str(spreadsheet_id or "").strip():
        holds.append({"action": "spreadsheet_id_missing", "reason": "SHEET_ID is not configured"})
    duplicate_columns = sorted(
        {int(w["column_index"]) for w in inspection["writes"]}
        & set(inspection["columns"].values())
    )
    if duplicate_columns:
        holds.append(
            {
                "action": "overlapping_owned_columns",
                "columns": duplicate_columns,
                "reason": "a proposed header column already holds another owned header",
            }
        )
    for below in inspection["data_below_target_columns"]:
        holds.append(
            {
                "action": "data_below_proposed_header",
                "header": below["header"],
                "column_index": below["column_index"],
                "rows": below["rows"],
                "count": below["count"],
                "reason": "the target column contains data; refusing to overwrite it",
            }
        )

    writes = [
        {**write, "in_current_grid": int(write["column_index"]) < current_columns}
        for write in inspection["writes"]
    ]
    columns_would_be = dict(inspection["columns"])
    for write in inspection["writes"]:
        columns_would_be[write["header"]] = int(write["column_index"])
    required_columns = max(0, int(inspection["required_end_column_index"]) + 1)
    expansion = max(0, required_columns - current_columns)
    prior_state = [
        {
            "range": f"'{TRACKS_TAB}'!{column_letter(int(w['column_index']))}1",
            "column_index": int(w["column_index"]),
            "prior_value": (
                str(headers[int(w["column_index"])] or "")
                if int(w["column_index"]) < len(headers)
                else ""
            ),
        }
        for w in writes
    ]
    new_state = [
        {
            "range": w["range"],
            "column_index": int(w["column_index"]),
            "value": w["value"],
        }
        for w in writes
    ]
    states = validation_states if isinstance(validation_states, dict) else None
    validation_preview = _validation_preview(columns_would_be, states, user_headers=user_headers)
    # A header being added cannot already carry a rule: the column does not exist yet. This is a
    # known-missing state, not an unverified one, even when the preview did not read rules.
    for request in validation_preview["requests"]:
        if request["header"] not in inspection["columns"]:
            request["state"] = "missing"
            request["state_detail"] = "column_does_not_exist_yet"
    if validation_error:
        validation_preview["read_error"] = str(validation_error)
    for request in validation_preview["requests"]:
        if request["state"] == "different_rule":
            holds.append(
                {
                    "action": "validation_conflict",
                    "header": request["header"],
                    "a1_range": request["a1_range"],
                    "observed_rule": (states or {}).get(request["header"], {}).get(
                        "observed_rule"
                    ),
                    "reason": (
                        "the column already carries a different data-validation rule; it is "
                        "never overwritten and needs review"
                    ),
                }
            )
        elif request["state"] == "unknown":
            holds.append(
                {
                    "action": "validation_readback_unavailable",
                    "header": request["header"],
                    "a1_range": request["a1_range"],
                    "rows_verified": request.get("rows_verified", 0),
                    "rows_expected": request.get("rows_expected", 0),
                    "error_category": request.get("error_category", ""),
                    "reason": request.get("state_detail")
                    or "the existing validation rule could not be read safely",
                }
            )
        elif request["state"] == "incomplete_coverage":
            holds.append(
                {
                    "action": "validation_incomplete_coverage",
                    "header": request["header"],
                    "a1_range": request["a1_range"],
                    "rows_verified": request.get("rows_verified", 0),
                    "rows_expected": request.get("rows_expected", 0),
                    "reason": (
                        "the expected rule is not on every data row; it is never overwritten "
                        "or reported as installed from a partial read"
                    ),
                }
            )
    fingerprint = _setup_fingerprint(
        spreadsheet_id,
        resolved.get("sheet_id"),
        headers,
        new_state,
        expansion,
        validation_preview["requests"],
    )
    validation_complete = bool(validation_preview["requests"]) and all(
        request["state"] == "already_installed" for request in validation_preview["requests"]
    )
    already_set_up = not writes and not holds
    return {
        "version": SHEET_SETUP_VERSION,
        "generated_utc": _utc_iso(now),
        "preview_only": True,
        "spreadsheet_id": str(spreadsheet_id or ""),
        "tab": TRACKS_TAB,
        "sheet_id": resolved.get("sheet_id"),
        "sheet_id_ok": bool(resolved.get("ok")),
        "columns": inspection["columns"],
        "columns_would_be": columns_would_be,
        "missing_headers": inspection["missing_headers"],
        "headers_present": [name for name in setup_headers if name in inspection["columns"]],
        "writes": writes,
        "prior_state": prior_state,
        "new_state": new_state,
        "grid": {
            "current_column_count": current_columns,
            "required_column_count": required_columns,
            "columns_to_append": expansion,
            "current_row_count": int(grid.get("rowCount") or 0),
        },
        "data_below_target_columns": inspection["data_below_target_columns"],
        "holds": holds,
        "hold_count": len(holds),
        "already_set_up": bool(already_set_up),
        "no_op": bool(already_set_up),
        "fingerprint": fingerprint,
        # Private precondition snapshot: compared again immediately before any write.
        "_headers_snapshot": [str(h or "") for h in headers],
        "rollback": {
            "restore": [
                {"range": p["range"], "value": p["prior_value"]} for p in prior_state
            ],
            "note": "headers are the only cells written; data rows are never touched",
        },
        "validation": build_validation_requests(
            int(resolved["sheet_id"]), include_key_columns=include_key_columns
        ) if resolved.get("ok") else None,
        "validation_preview": validation_preview,
        "validation_setup_complete": validation_complete,
        "apply_preview": _apply_preview(
            writes,
            expansion,
            int(inspection["append_start_index"]),
            [
                request
                for request in validation_preview["requests"]
                if request["state"] in ("missing", "unverified")
            ],
        ),
        "limitation": SETUP_LIMITATION,
        "safety": {
            "planning_writes": 0,
            "single_atomic_batch_update": True,
            "reads_only_in_grid_ranges": True,
            "preserves_existing_columns_order_data_formulas_and_validations": True,
            "writes_only_missing_header_cells": True,
            "installs_data_validation": True,
            "validation_scope": "the two user-owned columns only; a foreign rule is a hold",
            "residual_race": (
                "A concurrent edit between the bounded precondition reads and the atomic "
                "batchUpdate is not locked out; the write applies to the sheet as it is at that "
                "moment. Read-back reports any resulting mismatch as partial. Re-preview and "
                "re-approve after an external change."
            ),
            "requires": "exact fingerprint, SHEET_SETUP_APPLY_ENABLED=true, DRY_RUN=false, journal",
        },
    }


def _gate(config: Any, allow_writes: bool) -> bool:
    if allow_writes:
        return True
    enabled = False
    try:
        enabled = bool(config.get_bool(SHEET_SETUP_APPLY_ENABLED, False))
    except Exception:
        enabled = bool(getattr(config, SHEET_SETUP_APPLY_ENABLED.lower(), False))
    return enabled and not bool(getattr(config, "dry_run", True))


def _refused(reason: str, detail: str = "", **extra: Any) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "applied": False,
        "refused": reason,
        "detail": detail,
        "status": "refused",
        "writes": 0,
    }
    payload.update(extra)
    return payload



def _live_validation_states(
    service: Any,
    spreadsheet_id: str,
    sheet_id: int,
    user_columns: Dict[str, int],
    current_columns: int,
    row_count: int,
    user_headers: Sequence[str] = USER_OWNED_HEADERS,
) -> Dict[str, Any]:
    """Apply-time precondition: the same full-coverage verification as the preview."""
    return _verify_user_columns(
        service, spreadsheet_id, user_columns, current_columns, row_count, user_headers=user_headers
    )["states"]


def apply_sheet_setup(
    service: Any,
    config: Any,
    plan: Dict[str, Any],
    *,
    approval_hash: str,
    journal_path: Optional[str] = None,
    allow_writes: bool = False,
    now: Optional[datetime] = None,
    include_key_columns: bool = False,
) -> Dict[str, Any]:
    """Apply a previewed setup after the exact digest is approved.

    Preconditions are re-read from live metadata, the bounded header range, the in-grid target
    columns and the two user columns' validation rules immediately before writing. The grid
    expansion, every missing header cell and every missing ``ONE_OF_LIST`` rule go in one ordered
    ``batchUpdate`` so a rejected request writes nothing. Read-back verifies the grid dimensions,
    exact header text and both rules; a partial or unverifiable result is never success.
    """
    expected = str(plan.get("fingerprint") or "")
    supplied = str(approval_hash or "").strip()
    if not expected or supplied != expected:
        return {
            "applied": False,
            "refused": "approval_hash_mismatch",
            "expected_fingerprint": expected,
            "supplied": supplied,
            "writes": 0,
        }
    if plan.get("holds"):
        return {
            "applied": False,
            "refused": "preview_has_holds",
            "holds": plan.get("holds"),
            "writes": 0,
        }
    spreadsheet_id = str(plan.get("spreadsheet_id") or "")
    sheet_id = plan.get("sheet_id")
    if isinstance(sheet_id, bool) or not isinstance(sheet_id, int) or sheet_id < 0:
        return _refused(
            "sheet_id_unavailable", "refusing to write with a placeholder sheet id"
        )

    stamp = _utc_iso(now)
    journal = Path(journal_path) if journal_path else None

    def journal_entry(entry: Dict[str, Any]) -> None:
        if journal is None:
            return
        journal.parent.mkdir(parents=True, exist_ok=True)
        with closing(journal.open("a", encoding="utf-8")) as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    # --- Precondition 1: live metadata (sheet identity, grid dimensions). ---------------------
    try:
        metadata = service.get_spreadsheet_metadata(spreadsheet_id)
    except Exception as exc:
        return _refused(
            "metadata_read_failed",
            _safe_error(exc, spreadsheet_id),
            journal=str(journal_path or ""),
        )
    resolved = resolve_tracks_sheet_id(metadata)
    if not resolved.get("ok"):
        return _refused(
            "sheet_id_unavailable",
            f"Tracks metadata is no longer usable: {resolved.get('reason')}",
            journal=str(journal_path or ""),
        )
    if int(resolved["sheet_id"]) != int(sheet_id):
        return _refused(
            "stale_preview",
            "the Tracks sheetId changed since the preview; regenerate the preview",
            journal=str(journal_path or ""),
        )
    grid = resolved.get("grid") or {}
    current_columns = int(grid.get("columnCount") or 0)
    row_count = int(grid.get("rowCount") or 0)
    if current_columns < 1:
        return _refused(
            "grid_metadata_invalid",
            "spreadsheet metadata reported no usable Tracks column count",
            journal=str(journal_path or ""),
        )

    # --- Precondition 2: bounded live header read (never beyond the grid). --------------------
    last_column = column_letter(current_columns - 1)
    header_range = f"'{TRACKS_TAB}'!A1:{last_column}1"
    try:
        header_values = service.read_values(spreadsheet_id, header_range)
    except Exception as exc:
        return _refused(
            "header_read_failed",
            _safe_error(exc, spreadsheet_id),
            range=header_range,
            journal=str(journal_path or ""),
        )
    live_headers = _trim_trailing_blank(
        (header_values[0] if header_values else [])[:current_columns], current_columns
    )
    preview_headers = _trim_trailing_blank(plan.get("_headers_snapshot") or [])
    if plan.get("_headers_snapshot") is not None and live_headers != preview_headers:
        return _refused(
            "stale_preview",
            "the Tracks header changed since the preview; regenerate the preview",
            journal=str(journal_path or ""),
        )

    setup_headers = SETUP_HEADERS_WITH_KEY if include_key_columns else SETUP_HEADERS
    user_headers = USER_OWNED_HEADERS_WITH_KEY if include_key_columns else USER_OWNED_HEADERS
    inspection = inspect_headers(live_headers, [], setup_headers=setup_headers)
    live_writes = inspection["writes"]
    planned_writes = list(plan.get("writes") or [])
    if [int(w["column_index"]) for w in live_writes] != [
        int(w["column_index"]) for w in planned_writes
    ] or [w["value"] for w in live_writes] != [w["value"] for w in planned_writes]:
        return _refused(
            "stale_preview",
            "the live owned-header layout no longer matches the approved preview",
            journal=str(journal_path or ""),
        )

    grid_plan = plan.get("grid") or {}
    required_columns = max(
        [int(w["column_index"]) + 1 for w in live_writes] + [current_columns]
    )
    expansion = max(0, required_columns - current_columns)
    if expansion != int(grid_plan.get("columns_to_append") or 0):
        return _refused(
            "stale_preview",
            "the grid expansion differs from the approved preview; regenerate the preview",
            journal=str(journal_path or ""),
        )

    # --- Precondition 3: in-grid header targets must be blank, including formulas below. ------
    targets: List[Dict[str, Any]] = []
    for write in live_writes:
        index = int(write["column_index"])
        if index >= current_columns:
            targets.append(
                {
                    "header": write["value"],
                    "column_index": index,
                    "state": "out_of_grid",
                    "detail": "column does not exist yet; created by this apply's expansion",
                }
            )
            continue
        if index < len(live_headers) and live_headers[index].strip():
            return _refused(
                "target_not_empty",
                "the target header cell is no longer blank",
                range=write["range"],
                observed=str(live_headers[index]),
                journal=str(journal_path or ""),
            )
        occupied: List[int] = []
        if row_count >= 2:
            letter = column_letter(index)
            target_range = f"'{TRACKS_TAB}'!{letter}2:{letter}{row_count}"
            try:
                cell_values = service.read_values(
                    spreadsheet_id, target_range, value_render_option="FORMULA"
                )
            except Exception as exc:
                return _refused(
                    "target_read_failed",
                    _safe_error(exc, spreadsheet_id),
                    range=target_range,
                    journal=str(journal_path or ""),
                )
            occupied = [
                row_number
                for row_number, row in enumerate(cell_values, start=2)
                if row and str(row[0] or "").strip()
            ]
        if occupied:
            return _refused(
                "target_not_empty",
                "the target column contains values or formulas; refusing to overwrite it",
                range=write["range"],
                observed_rows=occupied[:10],
                observed_row_count=len(occupied),
                journal=str(journal_path or ""),
            )
        targets.append(
            {"header": write["value"], "column_index": index, "state": "in_grid_blank"}
        )

    if any(
        int(live_writes[i + 1]["column_index"]) != int(live_writes[i]["column_index"]) + 1
        for i in range(len(live_writes) - 1)
    ):
        return _refused(
            "non_contiguous_targets",
            "the missing headers are not contiguous after the last occupied column",
            journal=str(journal_path or ""),
        )

    # --- Precondition 4: validation rules must be readable and never overwritten. ------------
    columns_after_headers = dict(inspection["columns"])
    for write in inspection["writes"]:
        columns_after_headers[write["header"]] = int(write["column_index"])
    user_columns = {
        header: int(index)
        for header, index in columns_after_headers.items()
        if header in user_headers
    }
    validation_states = _live_validation_states(
        service,
        spreadsheet_id,
        int(sheet_id),
        user_columns,
        current_columns,
        row_count,
        user_headers=user_headers,
    )
    for header, entry in validation_states.items():
        if entry.get("state") == "different_rule":
            journal_entry(
                {
                    "utc": stamp,
                    "event": "validation_conflict",
                    "approval_hash": expected,
                    "header": header,
                    "a1_range": entry.get("a1_range"),
                    "observed_rule": entry.get("observed_rule"),
                }
            )
            return _refused(
                "validation_conflict",
                "the column already carries a different data-validation rule; it will not be "
                "overwritten. Review the rule and regenerate the preview.",
                header=header,
                a1_range=entry.get("a1_range"),
                observed_rule=entry.get("observed_rule"),
                journal=str(journal_path or ""),
            )
        if entry.get("state") == "unknown":
            limit = entry.get("reason") == "validation_read_limit_exceeded"
            return _refused(
                "validation_read_limit_exceeded" if limit else "validation_readback_unavailable",
                str(entry.get("detail") or entry.get("reason") or ""),
                header=header,
                a1_range=entry.get("a1_range"),
                rows_verified=entry.get("rows_verified", 0),
                rows_expected=entry.get("rows_expected", 0),
                error_category=entry.get("error_category", ""),
                journal=str(journal_path or ""),
            )
        if entry.get("state") == "incomplete_coverage":
            return _refused(
                "validation_incomplete_coverage",
                "the expected rule is not on every data row; the column is left untouched",
                header=header,
                a1_range=entry.get("a1_range"),
                rows_verified=entry.get("rows_verified", 0),
                rows_expected=entry.get("rows_expected", 0),
                divergent_rows=entry.get("divergent_rows") or [],
                journal=str(journal_path or ""),
            )
    needed_validations = [
        header
        for header in user_headers
        if header in user_columns
        and validation_states.get(header, {}).get("state") == "missing"
    ]

    # --- Nothing to do: verified no-op (headers and both rules already installed). -----------
    if not live_writes and not needed_validations:
        journal_entry(
            {
                "utc": stamp,
                "event": "noop_verified",
                "approval_hash": expected,
                "sheet_id": sheet_id,
                "headers_present": len(preview_headers),
                "validation_states": {
                    header: entry.get("state")
                    for header, entry in validation_states.items()
                },
            }
        )
        return {
            "applied": True,
            "already_applied": True,
            "writes": 0,
            "status": "already_set_up",
            "validation_installed": all(
                entry.get("state") == "already_installed"
                for entry in validation_states.values()
            ),
            "validation": validation_states,
            "journal": str(journal_path or ""),
        }

    if not _gate(config, allow_writes):
        return _refused(
            "apply_disabled",
            f"Set {SHEET_SETUP_APPLY_ENABLED}=true and DRY_RUN=false, and pass the explicit "
            "apply switch, before any header or dropdown is written",
        )
    if not journal_path:
        return _refused(
            "journal_required", "refusing an unauditable write; supply a journal path"
        )

    requests: List[Dict[str, Any]] = []
    start_column = end_column = 0
    if expansion:
        requests.append(
            {
                "appendDimension": {
                    "sheetId": int(sheet_id),
                    "dimension": "COLUMNS",
                    "length": int(expansion),
                }
            }
        )
    if live_writes:
        start_column = int(live_writes[0]["column_index"])
        end_column = int(live_writes[-1]["column_index"]) + 1
        requests.append(
            {
                "updateCells": {
                    "range": {
                        "sheetId": int(sheet_id),
                        "startRowIndex": 0,
                        "endRowIndex": 1,
                        "startColumnIndex": start_column,
                        "endColumnIndex": end_column,
                    },
                    "rows": [
                        {
                            "values": [
                                {"userEnteredValue": {"stringValue": w["value"]}}
                                for w in live_writes
                            ]
                        }
                    ],
                    "fields": "userEnteredValue",
                }
            }
        )
    for header in needed_validations:
        requests.append(
            build_data_validation_request(int(sheet_id), int(user_columns[header]), header)
        )

    journal_entry(
        {
            "utc": stamp,
            "event": "batch_intended",
            "approval_hash": expected,
            "sheet_id": sheet_id,
            "transport": "spreadsheets.batchUpdate",
            "atomic": True,
            "request_kinds": [next(iter(request)) for request in requests],
            "range": (
                f"'{TRACKS_TAB}'!{column_letter(start_column)}1:"
                f"{column_letter(end_column - 1)}1"
                if live_writes
                else ""
            ),
            "headers": [w["value"] for w in live_writes],
            "target_states": targets,
            "grid_before": {"rows": row_count, "columns": current_columns},
            "grid_expansion": expansion,
            "validation_intended": [
                {
                    "header": header,
                    "a1_range": validation_states[header]["a1_range"],
                    "values_count": len(_expected_validation_values(header)),
                }
                for header in needed_validations
            ],
            "validation_installed": bool(needed_validations),
        }
    )

    # --- One ordered, atomic batchUpdate: expansion, header cells, missing rules. ------------
    try:
        service.batch_update(spreadsheet_id, requests)
    except Exception as exc:
        detail = _safe_error(exc, spreadsheet_id)
        status = _http_status(exc)
        journal_entry(
            {
                "utc": stamp,
                "event": "batch_failed",
                "approval_hash": expected,
                "outcome": "refused" if status else "unknown",
                "http_status": status,
                "detail": detail,
                "grid_before": {"rows": row_count, "columns": current_columns},
                "validation_intended": needed_validations,
            }
        )
        if status:
            return {
                "applied": False,
                "refused": "batch_update_rejected",
                "status": "refused",
                "detail": detail,
                "http_status": status,
                "writes": 0,
                "validation_installed": False,
                "journal": str(journal_path),
            }
        return {
            "applied": False,
            "refused": "batch_update_unknown",
            "status": "unknown",
            "detail": detail,
            "writes": len(live_writes),
            "confirmed_writes": 0,
            "validation_installed": False,
            "journal": str(journal_path),
        }

    # --- Read-back: grid dimensions, exact header text and both validation rules. ------------
    try:
        verified_meta = service.get_spreadsheet_metadata(spreadsheet_id)
        verified = resolve_tracks_sheet_id(verified_meta)
        if not verified.get("ok"):
            raise RuntimeError(f"Tracks tab unreadable after apply: {verified.get('reason')}")
        columns_after = int((verified.get("grid") or {}).get("columnCount") or 0)
        rows_after = int((verified.get("grid") or {}).get("rowCount") or 0)
        if columns_after < 1:
            raise RuntimeError("metadata reported no usable column count after apply")
        after_values = service.read_values(
            spreadsheet_id, f"'{TRACKS_TAB}'!A1:{column_letter(columns_after - 1)}1"
        )
        verified_rules = _verify_user_columns(
            service,
            spreadsheet_id,
            {header: int(user_columns[header]) for header in user_headers if header in user_columns},
            columns_after,
            rows_after,
            user_headers=user_headers,
        )
        if verified_rules["error"] == "validation_read_failed":
            raise RuntimeError(
                f"validation read-back failed: {verified_rules['detail'] or 'unreadable rules'}"
            )
        validation_after: Dict[str, Any] = dict(verified_rules["states"])
    except Exception as exc:
        detail = _safe_error(exc, spreadsheet_id)
        journal_entry(
            {
                "utc": stamp,
                "event": "readback",
                "verified": False,
                "outcome": "unknown",
                "detail": detail,
                "validation_readback": "unavailable",
            }
        )
        return {
            "applied": False,
            "refused": "readback_failed",
            "status": "unknown",
            "detail": detail,
            "writes": len(live_writes),
            "confirmed_writes": 0,
            "validation_installed": False,
            "validation_readback": "unavailable",
            "journal": str(journal_path),
        }

    headers_after = _trim_trailing_blank(
        (after_values[0] if after_values else [])[: max(columns_after, end_column)],
        max(columns_after, end_column),
    )
    missing: List[str] = []
    for write in live_writes:
        index = int(write["column_index"])
        observed = headers_after[index] if index < len(headers_after) else ""
        if observed != write["value"]:
            missing.append(write["value"])
    prior_unchanged = headers_after[: (start_column if start_column else 0)] == live_headers[
        : (start_column if start_column else 0)
    ]
    grid_ok = columns_after >= required_columns
    validation_missing = [
        header
        for header, entry in validation_after.items()
        if entry.get("state") != "already_installed"
    ]
    completed = not missing and prior_unchanged and grid_ok and not validation_missing
    observed = {
        "grid_after": columns_after,
        "expected_grid_columns": required_columns,
        "grid_expanded": grid_ok,
        "headers_written": [w["value"] for w in live_writes if w["value"] not in missing],
        "missing": missing,
        "prior_headers_unchanged": prior_unchanged,
        "validation_installed": not validation_missing,
        "validation_readback": "verified" if not validation_missing else "mismatch",
        "validation": validation_after,
    }
    journal_entry(
        {
            "utc": stamp,
            "event": "readback",
            "verified": completed,
            "outcome": "completed" if completed else "partial",
            "observed": observed,
        }
    )
    if not completed:
        return {
            "applied": False,
            "refused": "validation_readback_mismatch" if validation_missing else "readback_mismatch",
            "status": "partial",
            "detail": "the batch was accepted but read-back did not match the approved plan",
            "writes": len(live_writes),
            "confirmed_writes": len(live_writes) - len(missing),
            "observed": observed,
            "validation_installed": not validation_missing,
            "validation_missing": validation_missing,
            "journal": str(journal_path),
        }
    return {
        "applied": True,
        "already_applied": False,
        "refused": "",
        "writes": len(live_writes),
        "validation_writes": len(needed_validations),
        "status": "completed",
        "verified": True,
        "observed": observed,
        "validation_installed": True,
        "validation": validation_after,
        "targets": targets,
        "journal": str(journal_path),
        "rollback": plan.get("rollback"),
    }
