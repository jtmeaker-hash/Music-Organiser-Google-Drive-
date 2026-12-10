"""
Google Sheets v4 API client for read-only master library index loading, header schema
verification, duplicate/missing Drive ID detection, and audited write helpers.
"""
import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

from .read_only import controlled_sheets_request, read_only_request

from ..core.artist_rules import (
    ARTIST_RULES_HEADERS,
    ARTIST_RULES_TAB_NAME,
    ArtistRule,
    artist_rule_to_sheet_row,
    parse_artist_rules_sheet,
)
from ..core.matcher import norm
from ..core.rules import EXTRA_HEADERS

_VALID_DRIVE_ID_HEADERS = {
    "id", "fileid", "driveid", "drivefileid", "googledriveid", "googlefileid", "trackid",
}
_EXPECTED_FIELD_HEADER_ALIASES = {
    2: {"genre", "parentgenre", "primarygenre"},
    3: {"subgenre", "subgenres", "secondarygenre", "style"},
    4: {"bpm", "tempo", "bpmfull"},
    5: {"key", "camelot", "camelotkey", "musicalkey", "initialkey"},
}
_DRIVE_ID_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{10,80}$")


@dataclass
class VerifiedSheetIndex:
    """Validated read-only snapshot of the Google Sheets 'Tracks' tab."""
    schema_valid: bool
    schema_error: str = ""
    headers: List[str] = field(default_factory=list)
    unique_rows_by_id: Dict[str, Tuple[int, List[str]]] = field(default_factory=dict)
    duplicate_ids: Dict[str, List[int]] = field(default_factory=dict)
    missing_id_rows: List[int] = field(default_factory=list)
    verified_identities: Dict[str, Tuple[str, str]] = field(default_factory=dict)
    total_data_rows: int = 0
    drive_id_col: int = 14
    columns: Dict[int, int] = field(default_factory=dict)


def resolve_tracks_headers(header_row: List[Any]) -> VerifiedSheetIndex:
    """Map explicit aliases to the canonical review layout used by the rules engine."""
    headers = [str(value or "").strip() for value in header_row]
    padded = headers + [""] * max(0, 27 - len(headers))
    if not any(headers):
        return VerifiedSheetIndex(False, "INCOMPATIBLE_HEADERS: missing Tracks header")
    for i, expected in enumerate(EXTRA_HEADERS, 16):
        if padded[i] and padded[i] != expected:
            return VerifiedSheetIndex(False, f"INCOMPATIBLE_REVIEW_HEADERS: column {i + 1}", headers)
    normalized = [norm(header) for header in padded]
    columns = {}
    aliases = {
        **_EXPECTED_FIELD_HEADER_ALIASES,
        14: _VALID_DRIVE_ID_HEADERS,
        0: {"title", "tracktitle", "songtitle"},
        1: {"artist", "artists", "primaryartist"},
        11: {"processingstatus", "status"},
        12: {"analysisconfidence", "confidence"},
        15: {"notesoverride", "notes", "override", "manualoverride"},
    }
    for canonical, accepted in aliases.items():
        matches = [i for i, label in enumerate(normalized) if label in accepted and not 16 <= i <= 26]
        if len(matches) > 1:
            return VerifiedSheetIndex(False, f"INCOMPATIBLE_HEADERS: ambiguous aliases for field {canonical}", headers)
        if matches:
            columns[canonical] = matches[0]
        elif canonical in (2, 3, 4, 5, 14):
            if normalized[canonical]:
                return VerifiedSheetIndex(False, f"INCOMPATIBLE_HEADERS: missing field at column {canonical + 1}", headers)
            columns[canonical] = canonical
    if len(set(columns.values())) != len(columns):
        return VerifiedSheetIndex(False, "INCOMPATIBLE_HEADERS: overlapping field mappings", headers)
    return VerifiedSheetIndex(True, headers=headers, drive_id_col=columns[14], columns=columns)


# Explicit identity / row-payload headers of the Tracks layouts the engine accepts.
#
# There is deliberately NO positional fallback for Title or Artist. The live library's A and B are
# "Original Filename" and "Source Folder": a nonblank header means exactly what it says, so those
# columns can never receive a track title or artist name.
ROW_PAYLOAD_HEADER_ALIASES = {
    "original_filename": {"originalfilename", "originalname", "originalfile", "filename"},
    "source_folder": {"sourcefolder", "sourcepath", "originalfolder", "sourcefolderpath"},
    "drive_url": {"drivefileurl", "driveurl", "fileurl", "googlefileurl"},
    "title": {"title", "tracktitle", "songtitle"},
    "artist": {"artist", "artists", "primaryartist", "artistname", "performer", "performers"},
}

# Roles a recovered row may carry, in write order, with the human label used in diagnostics.
ROW_PAYLOAD_ROLE_LABELS = {
    "original_filename": "Original Filename",
    "source_folder": "Source Folder",
    "title": "Title",
    "artist": "Artist",
    "drive_url": "Drive File URL",
    "drive_id": "Drive File ID",
}

ROW_PAYLOAD_LAYOUTS = {
    "original_filename": "the legacy Tracks layout, which carries an Original Filename column",
    "title_artist": "a Tracks layout with explicit Title and Artist columns",
}


def resolve_row_payload_columns(header_row: List[Any]) -> Dict[str, Any]:
    """Resolve exactly which cells a recovered row may write, from explicit headers only.

    Reuses :func:`resolve_tracks_headers` for the schema check and the Drive ID slot, then maps each
    payload role from its own header aliases. Two layouts are supported:

    * ``original_filename`` — an ``Original Filename`` column exists (the live sheet). The row carries
      the original filename, the verified source folder, the exact Drive ID and whatever else has an
      explicit header; blank metadata stays blank.
    * ``title_artist`` — explicit ``Title`` *and* ``Artist`` columns exist.

    Nothing is inferred from a column's position: a nonblank header that is not a recognised alias is
    simply not written. Missing, duplicated or overlapping headers are refusals with the actual
    headers named in ``detail``.
    """
    index = resolve_tracks_headers(header_row)
    headers = [str(value or "").strip() for value in header_row]
    normalized = [norm(value) for value in headers]
    out: Dict[str, Any] = {
        "ok": False,
        "schema_valid": bool(index.schema_valid),
        "schema_error": str(index.schema_error or ""),
        "layout": "",
        "positions": {},
        "labels": {},
        "writes": {},
        "missing": [],
        "conflicts": [],
        "detail": "",
    }
    if not index.schema_valid:
        out["missing"] = list(ROW_PAYLOAD_ROLE_LABELS)
        out["detail"] = str(index.schema_error or "the Tracks header layout is not recognised")
        return out

    found: Dict[str, int] = {}
    for role, accepted in ROW_PAYLOAD_HEADER_ALIASES.items():
        matches = [i for i, label in enumerate(normalized) if label in accepted]
        if len(matches) > 1:
            out["conflicts"].append(role)
        elif matches:
            found[role] = int(matches[0])

    positions = dict(found)
    # The Drive ID slot comes from the shared contract: an explicit header, or the documented legacy
    # O slot that the index already validates against sample values.
    drive_position = int(index.drive_id_col)
    for role, position in positions.items():
        if int(position) == drive_position:
            out["conflicts"].append(role)
    positions["drive_id"] = drive_position

    if "original_filename" in found:
        out["layout"] = "original_filename"
    elif "title" in found and "artist" in found:
        out["layout"] = "title_artist"
    else:
        if "original_filename" not in found:
            out["missing"].append("original_filename")
        if "title" not in found:
            out["missing"].append("title")
        if "artist" not in found:
            out["missing"].append("artist")

    out["positions"] = {role: int(pos) for role, pos in positions.items()}
    out["labels"] = {
        role: (headers[pos] if 0 <= pos < len(headers) else "")
        for role, pos in out["positions"].items()
    }
    out["writes"] = {
        role: _col_letter(pos + 1) for role, pos in out["positions"].items()
    }

    def _where(role: str) -> str:
        if role not in out["positions"]:
            return "none"
        position = out["positions"][role]
        label = out["labels"].get(role) or "(blank header)"
        return f"column {position + 1} ({_col_letter(position + 1)}) {label!r}"

    parts = [
        "no positional fallback is used: " + ", ".join(
            f"{ROW_PAYLOAD_ROLE_LABELS[role]}={_where(role)}" for role in ROW_PAYLOAD_ROLE_LABELS
        ),
        "layout=" + (out["layout"] or "unresolved"),
    ]
    if out["missing"]:
        out["missing"] = [role for role in out["missing"] if role]
        parts.append(
            "a row needs either an 'Original Filename' column or both 'Title' and 'Artist' columns; "
            "none was found for " + ", ".join(out["missing"])
        )
    if out["conflicts"]:
        parts.append(
            "duplicate or overlapping headers for " + ", ".join(out["conflicts"])
        )
    out["detail"] = "; ".join(parts)
    out["ok"] = bool(out["layout"]) and not out["conflicts"] and not out["missing"]
    return out


def normalize_tracks_row(raw, index):
    original = [str(cell) if cell is not None else "" for cell in raw]
    padded = original + [""] * max(0, 27 - len(original))
    canonical = padded[:27]
    for opt_slot in (0, 1, 11, 12, 15):
        if opt_slot not in index.columns and opt_slot < len(index.headers) and index.headers[opt_slot].strip():
            canonical[opt_slot] = ""
    for dest, source in index.columns.items():
        canonical[dest] = padded[source] if source < len(padded) else ""
    return canonical


def validate_and_index_tracks_sheet(
    header_row: List[Any], data_rows: List[List[Any]]
) -> VerifiedSheetIndex:
    """Validate the Tracks layout and index exact IDs, excluding ambiguous rows."""
    index = resolve_tracks_headers(header_row)
    if not index.schema_valid:
        return index
    drive_col, headers = index.drive_id_col, index.headers
    if drive_col >= len(headers) or not headers[drive_col]:
        sample = [str(r[drive_col]).strip() for r in data_rows
                  if len(r) > drive_col and str(r[drive_col] or "").strip()][:10]
        if sample and not all(_DRIVE_ID_TOKEN_RE.fullmatch(value) for value in sample):
            return VerifiedSheetIndex(False, "INCOMPATIBLE_HEADERS: invalid legacy Drive IDs", headers)

    # 5. Index rows starting at real sheet row 2 (never using fake row 999)
    seen_rows: Dict[str, List[Tuple[int, List[str]]]] = {}
    missing_id_rows: List[int] = []

    for offset, raw_r in enumerate(data_rows):
        row_num = offset + 2
        str_row = [str(cell) if cell is not None else "" for cell in raw_r]
        if not any(c.strip() for c in str_row):
            continue
        fid = str_row[drive_col].strip() if len(str_row) > drive_col else ""
        if not fid:
            missing_id_rows.append(row_num)
            continue
        padded_r = normalize_tracks_row(str_row, index)
        seen_rows.setdefault(fid, []).append((row_num, padded_r))

    unique_by_id: Dict[str, Tuple[int, List[str]]] = {}
    duplicate_ids: Dict[str, List[int]] = {}
    verified_identities: Dict[str, Tuple[str, str]] = {}

    for fid, entries in seen_rows.items():
        if len(entries) > 1:
            duplicate_ids[fid] = [r_num for r_num, _ in entries]
        else:
            r_num, r_vals = entries[0]
            unique_by_id[fid] = (r_num, r_vals)
            if 1 in index.columns and 0 in index.columns:
                s_art = r_vals[1].strip()
                s_tit = r_vals[0].strip()
                if s_art and s_tit:
                    verified_identities[fid] = (s_art, s_tit)

    return VerifiedSheetIndex(
        schema_valid=True,
        headers=headers,
        unique_rows_by_id=unique_by_id,
        duplicate_ids=duplicate_ids,
        missing_id_rows=missing_id_rows,
        verified_identities=verified_identities,
        total_data_rows=len(data_rows),
        drive_id_col=drive_col, columns=index.columns,
    )


def _col_letter(index_1_based: int) -> str:
    result = ""
    idx = max(1, int(index_1_based))
    while idx:
        idx, rem = divmod(idx - 1, 26)
        result = chr(65 + rem) + result
    return result


VALIDATION_SPAN_FIELDS = "sheets(data(startRow,startColumn,rowData(values(dataValidation))))"
USER_ENTERED_CELL_FIELDS = (
    "sheets(properties(title),"
    "data(startRow,startColumn,rowData(values(userEnteredValue,effectiveValue,formattedValue))))"
)
SPREADSHEET_METADATA_FIELDS = (
    "properties(title),"
    "sheets(properties(sheetId,title,index,gridProperties(rowCount,columnCount)),"
    "protectedRanges(range,unprotectedRanges,warningOnly,description))"
)
_SINGLE_CELL_A1_RE = re.compile(r"^(?:(?:'((?:[^']|'')+)'|([^'!]+))!)?\$?([A-Za-z]+)\$?(\d+)$")


def _col_letters_to_index_0(letters: str) -> int:
    idx = 0
    for ch in letters.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _parse_single_cell_a1(a1_range: str) -> Optional[Tuple[str, int, int]]:
    """Parse a single-cell A1 range (e.g. ``Tracks!E59`` or ``'My Tab'!E59``) into ``(tab, row_0, col_0)``."""
    text = str(a1_range or "").strip()
    if not text or ":" in text:
        return None
    m = _SINGLE_CELL_A1_RE.fullmatch(text)
    if not m:
        return None
    quoted_tab, plain_tab, col_letters, row_str = m.groups()
    tab = (quoted_tab.replace("''", "'") if quoted_tab is not None else (plain_tab or "")).strip()
    row_1 = int(row_str)
    if row_1 < 1:
        return None
    return tab, row_1 - 1, _col_letters_to_index_0(col_letters)


def _unknown_cell_info(detail: str, *, formatted_value: str = "") -> Dict[str, Any]:
    return {
        "raw_type": "unknown",
        "raw_value": "",
        "formatted_value": formatted_value,
        "user_entered_value": {},
        "detail": detail,
    }


def parse_user_entered_value(cell_data: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Authoritatively classify one Google Sheets ``CellData`` dict by raw ``userEnteredValue`` type.

    Distinguishes true numeric ``numberValue`` from string-typed ``stringValue`` (e.g. ``170`` vs
    ``"170"``), formulas (``formulaValue``), booleans (``boolValue``), errors (``errorValue``),
    confirmed empty cells, and unavailable/missing ``userEnteredValue`` data (``unknown``).

    Never infers a raw storage type from ``formattedValue`` or ``effectiveValue``, and preserves
    the exact original string in ``raw_value`` without stripping whitespace.
    """
    if cell_data is None or not isinstance(cell_data, Mapping):
        return _unknown_cell_info("cell data unavailable")
    cell = dict(cell_data)
    uev = cell.get("userEnteredValue")
    ev = cell.get("effectiveValue")
    fmt = "" if cell.get("formattedValue") is None else str(cell.get("formattedValue"))
    has_nonempty_ev = isinstance(ev, Mapping) and bool(ev)
    if uev is None or not isinstance(uev, Mapping) or not uev:
        if fmt != "" or has_nonempty_ev:
            return _unknown_cell_info(
                "userEnteredValue missing for non-empty cell",
                formatted_value=fmt,
            )
        return {
            "raw_type": "empty",
            "raw_value": "",
            "formatted_value": "",
            "user_entered_value": {},
        }
    if "formulaValue" in uev:
        return {
            "raw_type": "formula",
            "raw_value": str(uev["formulaValue"]),
            "formatted_value": fmt,
            "user_entered_value": dict(uev),
        }
    if "errorValue" in uev:
        err_obj = uev["errorValue"]
        err_val = err_obj.get("type") if isinstance(err_obj, Mapping) else err_obj
        return {
            "raw_type": "error",
            "raw_value": str(err_val or ""),
            "formatted_value": fmt or str(err_val or ""),
            "user_entered_value": dict(uev),
        }
    if "boolValue" in uev:
        return {
            "raw_type": "bool",
            "raw_value": bool(uev["boolValue"]),
            "formatted_value": fmt or str(uev["boolValue"]),
            "user_entered_value": dict(uev),
        }
    if "numberValue" in uev:
        num = uev["numberValue"]
        if isinstance(num, bool) or not isinstance(num, (int, float)) or not math.isfinite(float(num)):
            return {
                "raw_type": "other",
                "raw_value": fmt,
                "formatted_value": fmt,
                "user_entered_value": dict(uev),
            }
        if isinstance(num, float) and num.is_integer():
            num = int(num)
        return {
            "raw_type": "number",
            "raw_value": num,
            "formatted_value": fmt if fmt != "" else str(num),
            "user_entered_value": dict(uev),
        }
    if "stringValue" in uev:
        sval = str(uev["stringValue"])
        return {
            "raw_type": "string" if sval != "" else "empty",
            "raw_value": sval,
            "formatted_value": fmt if fmt != "" else sval,
            "user_entered_value": dict(uev),
        }
    return {
        "raw_type": "other",
        "raw_value": fmt,
        "formatted_value": fmt,
        "user_entered_value": dict(uev),
    }


def _extract_cell_from_grid_block(
    block: Any,
    target_row_0: int,
    target_col_0: int,
) -> Tuple[Optional[Dict[str, Any]], str]:
    """Extract one exact ``CellData`` dict from a Google Sheets ``GridData`` block.

    Honours ``startRow``/``startColumn`` offsets and Google Sheets sparse ``GridData`` omission of
    trailing empty rows/cells, while failing closed (returning ``(None, reason)``) when a block
    does not cover the requested coordinate or omits nonzero anchor coordinates.
    """
    if not isinstance(block, Mapping):
        return None, "missing GridData block"
    has_sr = "startRow" in block and block.get("startRow") is not None
    has_sc = "startColumn" in block and block.get("startColumn") is not None
    try:
        start_row = int(block.get("startRow") or 0)
        start_col = int(block.get("startColumn") or 0)
    except (TypeError, ValueError):
        return None, "invalid GridData startRow/startColumn"
    if start_row < 0 or start_col < 0:
        return None, "negative GridData offset"
    if start_row > target_row_0 or start_col > target_col_0:
        return None, f"GridData offset ({start_row},{start_col}) starts after target ({target_row_0},{target_col_0})"

    r_off = target_row_0 - start_row
    c_off = target_col_0 - start_col
    row_data = block.get("rowData")
    if row_data is None:
        # In protobuf JSON, startRow==0 / startColumn==0 are omitted. For nonzero target coords,
        # a completely empty {} block lacking both anchors and rowData cannot prove emptiness.
        if (target_row_0 > 0 and not has_sr) or (target_col_0 > 0 and not has_sc):
            return None, "GridData missing nonzero startRow/startColumn anchor"
        return {}, ""
    if not isinstance(row_data, list):
        return None, "malformed GridData rowData"
    if r_off >= len(row_data):
        if target_row_0 > 0 and not has_sr:
            return None, "GridData rowData shorter than target without explicit startRow anchor"
        return {}, ""
    row_entry = row_data[r_off]
    if row_entry is None:
        return {}, ""
    if not isinstance(row_entry, Mapping):
        return None, "malformed GridData rowData entry"
    values = row_entry.get("values")
    if values is None:
        return {}, ""
    if not isinstance(values, list):
        return None, "malformed GridData rowData.values"
    if c_off >= len(values):
        if target_col_0 > 0 and not has_sc and target_row_0 > 0 and not has_sr:
            return None, "GridData row values shorter than target without explicit anchor"
        return {}, ""
    cell = values[c_off]
    if cell is None:
        return {}, ""
    if not isinstance(cell, Mapping):
        return None, "malformed GridData CellData"
    return dict(cell), ""


def _match_sheet_for_tab(sheets: List[Any], tab: str, *, single_tab_request: bool) -> Optional[Mapping[str, Any]]:
    """Find the exact sheet entry matching ``tab``, failing closed on title mismatch."""
    valid_sheets = [s for s in (sheets or []) if isinstance(s, Mapping)]
    if not valid_sheets:
        return None
    titled = [
        (str((s.get("properties") or {}).get("title") or ""), s)
        for s in valid_sheets
        if isinstance(s.get("properties"), Mapping) and (s.get("properties") or {}).get("title") is not None
    ]
    if titled:
        for title, sheet in titled:
            if title == tab:
                return sheet
        return None
    if single_tab_request and len(valid_sheets) == 1:
        return valid_sheets[0]
    return None


def read_cells_user_entered_grid(
    service: Any,
    spreadsheet_id: str,
    ranges: List[str],
    chunk_size: int = 100,
) -> Dict[str, Dict[str, Any]]:
    """Read raw ``userEnteredValue`` + ``formattedValue`` for exact single-cell A1 ranges.

    Respects sheet/tab identity, ``startRow``/``startColumn`` offsets, and sparse ``GridData``,
    preserving an explicit distinction between confirmed empty cells (``empty``) and missing or
    unreadable grid data (``unknown``).
    """
    out: Dict[str, Dict[str, Any]] = {}
    clean_ranges = [str(r) for r in ranges if str(r).strip()]
    for start in range(0, len(clean_ranges), max(1, int(chunk_size))):
        chunk = clean_ranges[start : start + max(1, int(chunk_size))]
        resp = service.spreadsheets().get(
            spreadsheetId=spreadsheet_id,
            ranges=chunk,
            includeGridData=True,
            fields=USER_ENTERED_CELL_FIELDS,
        ).execute(num_retries=3)
        sheets = (resp or {}).get("sheets") or []
        parsed_chunk = [(rng, _parse_single_cell_a1(rng)) for rng in chunk]
        tabs_in_chunk = {p[0] for _, p in parsed_chunk if p is not None}
        single_tab = len(tabs_in_chunk) <= 1
        tab_positions: Dict[str, int] = {}

        for rng, parsed in parsed_chunk:
            if parsed is None:
                out[rng] = _unknown_cell_info(f"unparseable single-cell A1 range: {rng!r}")
                continue
            tab_name, row_0, col_0 = parsed
            pos_idx = tab_positions.get(tab_name, 0)
            tab_positions[tab_name] = pos_idx + 1

            sheet = _match_sheet_for_tab(sheets, tab_name, single_tab_request=single_tab)
            if sheet is None:
                out[rng] = _unknown_cell_info(f"sheet/tab {tab_name!r} missing or mismatched in GridData response")
                continue
            data_blocks = sheet.get("data")
            if not isinstance(data_blocks, list) or not data_blocks:
                out[rng] = _unknown_cell_info("GridData missing for requested sheet")
                continue

            # Prefer the exact positional GridData block for this range; if the server returned
            # consolidated/wider blocks, search for an anchored block covering (row_0, col_0).
            cell_dict: Optional[Dict[str, Any]] = None
            err_detail = "GridData block missing for range"
            if pos_idx < len(data_blocks):
                cell_dict, err_detail = _extract_cell_from_grid_block(data_blocks[pos_idx], row_0, col_0)
            if cell_dict is None:
                for candidate_idx, candidate_block in enumerate(data_blocks):
                    if candidate_idx == pos_idx:
                        continue
                    cand_cell, _cand_err = _extract_cell_from_grid_block(candidate_block, row_0, col_0)
                    if cand_cell is not None:
                        cell_dict = cand_cell
                        err_detail = ""
                        break
            if cell_dict is None:
                out[rng] = _unknown_cell_info(err_detail)
            else:
                out[rng] = parse_user_entered_value(cell_dict)
    return out


def read_validation_span(
    service: Any, spreadsheet_id: str, sheet_title: str, a1_range: str
) -> Dict[str, Any]:
    """Read the ``dataValidation`` carried by every row of one bounded, in-grid column range.

    ``values.get`` never returns validation rules, so this uses ``spreadsheets.get`` with
    ``includeGridData`` and a minimal field mask. The returned ``startRow``/``startColumn`` are
    used to map each ``rowData`` entry back to its real sheet row, so a caller never has to
    assume that the response begins at the requested row. A row that the API omits is reported
    by the caller as carrying no rule, never as verified.

    The caller is responsible for keeping ``a1_range`` small enough to respect the transport's
    response-size limits; this function neither retries nor changes them.
    """
    range_name = a1_range if "!" in a1_range else f"'{sheet_title}'!{a1_range}"
    resp = service.spreadsheets().get(
        spreadsheetId=spreadsheet_id,
        ranges=[range_name],
        includeGridData=True,
        fields=VALIDATION_SPAN_FIELDS,
    ).execute(num_retries=3)
    sheets = resp.get("sheets") or []
    data = (sheets[0].get("data") if sheets else None) or []
    block = data[0] if data else {}
    start_row = int(block.get("startRow") or 0)
    start_column = int(block.get("startColumn") or 0)
    rows: List[Dict[str, Any]] = []
    for offset, row in enumerate(block.get("rowData") or []):
        values = (row or {}).get("values") or []
        rule = ((values[0] or {}).get("dataValidation") if values else None) or None
        rows.append({"row": start_row + offset + 1, "rule": rule})
    return {
        "a1_range": range_name,
        "start_row": start_row,
        "start_column": start_column,
        "rows": rows,
        "rows_returned": len(rows),
    }


class SheetsService:
    """Wrapper around Google Sheets v4 API."""

    def __init__(self, credentials: Optional[Credentials] = None, *, http: Any = None):
        # ``http`` is only for a controlled transport in tests; production always uses OAuth.
        if http is not None:
            self.service = build(
                "sheets", "v4", http=http, requestBuilder=read_only_request, cache_discovery=False
            )
        else:
            self.service = build("sheets", "v4", credentials=credentials, requestBuilder=read_only_request)

    def read_data_validation_span(
        self, spreadsheet_id: str, sheet_title: str, a1_range: str
    ) -> Dict[str, Any]:
        """Per-row validation rules for one bounded range (read-only)."""
        return read_validation_span(self.service, spreadsheet_id, sheet_title, a1_range)

    def read_cells_user_entered(
        self, spreadsheet_id: str, ranges: List[str], chunk_size: int = 100
    ) -> Dict[str, Dict[str, Any]]:
        """Read exact raw ``userEnteredValue`` metadata for single-cell ranges (read-only)."""
        return read_cells_user_entered_grid(self.service, spreadsheet_id, ranges, chunk_size=chunk_size)

    def get_spreadsheet_metadata(self, spreadsheet_id: str) -> Dict[str, Any]:
        """Fetch spreadsheet tab metadata and protected ranges (read-only)."""
        return self.service.spreadsheets().get(
            spreadsheetId=spreadsheet_id,
            fields=SPREADSHEET_METADATA_FIELDS,
        ).execute(num_retries=3)

    def read_values(
        self,
        spreadsheet_id: str,
        range_name: str,
        value_render_option: Optional[str] = None,
    ) -> List[List[Any]]:
        """Read one range with optional ``valueRenderOption`` (read-only)."""
        params: Dict[str, Any] = {"spreadsheetId": spreadsheet_id, "range": range_name}
        if value_render_option:
            params["valueRenderOption"] = value_render_option
        resp = self.service.spreadsheets().values().get(**params).execute(num_retries=3)
        return resp.get("values", [])

    def fetch_header_row(self, spreadsheet_id: str, range_name: str = "Tracks!1:1") -> List[Any]:
        """Fetch header row from master spreadsheet (read-only)."""
        resp = self.service.spreadsheets().values().get(
            spreadsheetId=spreadsheet_id,
            range=range_name,
        ).execute(num_retries=3)
        vals = resp.get("values", [[]])
        return vals[0] if vals else []

    def fetch_master_rows(self, spreadsheet_id: str, range_name: str = "Tracks!A2:AA") -> List[List[Any]]:
        """Fetch all track data rows from master spreadsheet (read-only)."""
        resp = self.service.spreadsheets().values().get(
            spreadsheetId=spreadsheet_id,
            range=range_name,
        ).execute(num_retries=3)
        return resp.get("values", [])

    def iter_tracks_rows(self, spreadsheet_id: str, last_column: str, batch_size: int = 1000):
        """Yield bounded pages using the declared grid bounds, including gaps."""
        metadata = self.service.spreadsheets().get(
            spreadsheetId=spreadsheet_id,
            fields="sheets(properties(title,gridProperties(rowCount)))",
        ).execute(num_retries=3)
        tracks = next((s["properties"] for s in metadata.get("sheets", [])
                       if s.get("properties", {}).get("title") == "Tracks"), None)
        if not tracks:
            raise ValueError("Tracks sheet is missing.")
        last_row = int(tracks["gridProperties"]["rowCount"])
        for start in range(2, last_row + 1, batch_size):
            end = min(last_row, start + batch_size - 1)
            rows = self.fetch_master_rows(spreadsheet_id, f"Tracks!A{start}:{last_column}{end}")
            yield from enumerate(rows, start)

    def load_verified_index(self, spreadsheet_id: str) -> VerifiedSheetIndex:
        """Fetch headers + rows (read-only) and validate schema, duplicate IDs, and missing IDs."""
        header_row = self.fetch_header_row(spreadsheet_id, "Tracks!1:1")
        last_col = _col_letter(max(27, len(header_row)))
        data_rows = self.fetch_master_rows(spreadsheet_id, f"Tracks!A2:{last_col}")
        return validate_and_index_tracks_sheet(header_row, data_rows)

    def fetch_row(self, spreadsheet_id: str, row_num: int) -> List[Any]:
        """Fetch a single row (columns A:AA)."""
        resp = self.service.spreadsheets().values().get(
            spreadsheetId=spreadsheet_id,
            range=f"Tracks!A{row_num}:AA{row_num}",
        ).execute(num_retries=3)
        vals = resp.get("values", [[]])
        return vals[0] if vals else []

    def verify_headers(self, spreadsheet_id: str) -> bool:
        """Verify that review headers in Q1:AA1 are empty or match expected schema."""
        resp = self.service.spreadsheets().values().get(
            spreadsheetId=spreadsheet_id,
            range="Tracks!Q1:AA1",
        ).execute(num_retries=3)
        header = resp.get("values", [[]])[0]
        header = header + [""] * (len(EXTRA_HEADERS) - len(header))
        return not any(v and v != expected for v, expected in zip(header, EXTRA_HEADERS))

    def create_pre_write_backup(
        self,
        spreadsheet_id: str,
        rows_to_backup: List[Tuple[int, List[Any]]],
        backup_dir: Path,
    ) -> Path:
        """Create a local JSON backup of original rows before any future approved update."""
        backup_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
        backup_path = backup_dir / f"music_vault_backup_{timestamp}.json"
        data = {
            "spreadsheet_id": spreadsheet_id,
            "created_utc": datetime.now(timezone.utc).isoformat(),
            "rows": [{"row": r_num, "values": vals} for r_num, vals in rows_to_backup],
        }
        with backup_path.open("w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        return backup_path

    def load_artist_rules_tab(
        self, spreadsheet_id: str, tab_name: str = ARTIST_RULES_TAB_NAME
    ) -> Tuple[List[ArtistRule], List[str]]:
        """
        Read-only fetch of the optional `Artist_Rules` tab from Google Sheets.
        Returns `([], [])` cleanly if the `Artist_Rules` tab has not been created yet.
        """
        metadata = self.service.spreadsheets().get(
            spreadsheetId=spreadsheet_id,
            fields="sheets(properties(title))",
        ).execute(num_retries=3)
        titles = {
            s.get("properties", {}).get("title", "")
            for s in metadata.get("sheets", [])
        }
        if tab_name not in titles:
            return [], []
        header_row = self.fetch_header_row(spreadsheet_id, f"'{tab_name}'!1:1")
        last_col = _col_letter(max(len(ARTIST_RULES_HEADERS), len(header_row)))
        data_rows = self.fetch_master_rows(spreadsheet_id, f"'{tab_name}'!A2:{last_col}")
        return parse_artist_rules_sheet(header_row, data_rows)

    @staticmethod
    def build_artist_rules_tab_payload(rules: List[ArtistRule]) -> List[List[str]]:
        """Build complete 2D sheet grid (`header + rows`) for staging/exporting the `Artist_Rules` tab."""
        return [list(ARTIST_RULES_HEADERS)] + [artist_rule_to_sheet_row(r) for r in rules]

    def read_data_validations(
        self, spreadsheet_id: str, sheet_title: str, a1_range: str
    ) -> Dict[str, Any]:
        """Compatibility wrapper: the rule carried by the first returned cell (read-only)."""
        span = self.read_data_validation_span(spreadsheet_id, sheet_title, a1_range)
        rows = span.get("rows") or []
        return {"rule": rows[0]["rule"] if rows else None, "rows_read": len(rows)}

    def apply_batch_updates(
        self,
        spreadsheet_id: str,
        updates: List[Tuple[int, List[Any], List[Any]]],
        allow_live_writes: bool = False,
    ) -> int:
        raise RuntimeError("Live Google Sheets writes are disabled in MusicVault.")


class ControlledSheetsService:
    """
    Explicitly opted-in Google Sheets v4 client for controlled writes to `Artist_Rules` and
    preview-approved `Tracks` cells ONLY (`valueInputOption='RAW'`).
    Physical Google Drive operations remain 100% blocked via `read_only_request` on `DriveService`.
    """

    def __init__(self, credentials: Optional[Credentials] = None, *, http: Any = None):
        if http is not None:
            self.service = build(
                "sheets",
                "v4",
                http=http,
                requestBuilder=controlled_sheets_request,
                cache_discovery=False,
            )
        else:
            self.service = build(
                "sheets", "v4", credentials=credentials, requestBuilder=controlled_sheets_request
            )

    def get_spreadsheet_metadata(self, spreadsheet_id: str) -> Dict[str, Any]:
        return self.service.spreadsheets().get(
            spreadsheetId=spreadsheet_id,
            fields=SPREADSHEET_METADATA_FIELDS,
        ).execute(num_retries=3)

    def read_values(
        self,
        spreadsheet_id: str,
        range_name: str,
        value_render_option: Optional[str] = None,
    ) -> List[List[Any]]:
        params: Dict[str, Any] = {"spreadsheetId": spreadsheet_id, "range": range_name}
        if value_render_option:
            # FORMULA exposes a formula below a target header even when it renders as blank.
            params["valueRenderOption"] = value_render_option
        resp = self.service.spreadsheets().values().get(**params).execute(num_retries=3)
        return resp.get("values", [])

    def read_data_validation_span(
        self, spreadsheet_id: str, sheet_title: str, a1_range: str
    ) -> Dict[str, Any]:
        """Per-row validation rules for one bounded range (read-only)."""
        return read_validation_span(self.service, spreadsheet_id, sheet_title, a1_range)

    def read_cells_user_entered(
        self, spreadsheet_id: str, ranges: List[str], chunk_size: int = 100
    ) -> Dict[str, Dict[str, Any]]:
        """Read exact raw ``userEnteredValue`` metadata for single-cell ranges (read-only)."""
        return read_cells_user_entered_grid(self.service, spreadsheet_id, ranges, chunk_size=chunk_size)

    def read_data_validations(
        self, spreadsheet_id: str, sheet_title: str, a1_range: str
    ) -> Dict[str, Any]:
        """Compatibility wrapper: the rule carried by the first returned cell (read-only)."""
        span = self.read_data_validation_span(spreadsheet_id, sheet_title, a1_range)
        rows = span.get("rows") or []
        return {"rule": rows[0]["rule"] if rows else None, "rows_read": len(rows)}

    def batch_read_values(
        self,
        spreadsheet_id: str,
        ranges: List[str],
        chunk_size: int = 100,
        value_render_option: Optional[str] = None,
    ) -> List[List[List[Any]]]:
        """Fetch multiple row ranges efficiently via `values().batchGet` (2 API reads for 157 rows vs 157 reads)."""
        out: List[List[List[Any]]] = []
        for start in range(0, len(ranges), max(1, int(chunk_size))):
            chunk = ranges[start : start + max(1, int(chunk_size))]
            params: Dict[str, Any] = {"spreadsheetId": spreadsheet_id, "ranges": chunk}
            if value_render_option:
                params["valueRenderOption"] = value_render_option
            resp = self.service.spreadsheets().values().batchGet(**params).execute(num_retries=3)
            v_ranges = resp.get("valueRanges", [])
            for idx in range(len(chunk)):
                vr = v_ranges[idx] if idx < len(v_ranges) else {}
                out.append(vr.get("values", []))
        return out

    def ensure_tab_exists(self, spreadsheet_id: str, tab_name: str, rows: int = 100, cols: int = 18) -> None:
        meta = self.get_spreadsheet_metadata(spreadsheet_id)
        titles = {s.get("properties", {}).get("title", "") for s in meta.get("sheets", [])}
        if tab_name in titles:
            return
        self.service.spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={
                "requests": [
                    {
                        "addSheet": {
                            "properties": {
                                "title": tab_name,
                                "gridProperties": {
                                    "rowCount": max(20, int(rows)),
                                    "columnCount": max(18, int(cols)),
                                },
                            }
                        }
                    }
                ]
            },
        ).execute(num_retries=3)

    def ensure_tab_min_columns(self, spreadsheet_id: str, tab_name: str, min_cols: int) -> Optional[int]:
        """Expand `tab_name` column count via `appendDimension` if `min_cols` exceeds current `columnCount`."""
        meta = self.get_spreadsheet_metadata(spreadsheet_id)
        for s in meta.get("sheets", []):
            props = s.get("properties", {})
            if props.get("title") == tab_name:
                cur_cols = int(props.get("gridProperties", {}).get("columnCount", 0))
                if cur_cols < int(min_cols):
                    self.service.spreadsheets().batchUpdate(
                        spreadsheetId=spreadsheet_id,
                        body={
                            "requests": [
                                {
                                    "appendDimension": {
                                        "sheetId": int(props["sheetId"]),
                                        "dimension": "COLUMNS",
                                        "length": int(min_cols) - cur_cols,
                                    }
                                }
                            ]
                        },
                    ).execute(num_retries=3)
                return cur_cols
        return None

    def write_values_raw(self, spreadsheet_id: str, range_name: str, values: List[List[Any]]) -> Dict[str, Any]:
        return self.service.spreadsheets().values().update(
            spreadsheetId=spreadsheet_id,
            range=range_name,
            valueInputOption="RAW",
            body={"values": values},
        ).execute(num_retries=3)

    def write_values_raw_once(
        self, spreadsheet_id: str, range_name: str, values: List[List[Any]]
    ) -> Dict[str, Any]:
        """Exactly one transport attempt of the same RAW range write, with no automatic retry.

        ``write_values_raw`` asks the client for ``num_retries=3``, so a 429/5xx response is
        retried transparently and the caller cannot claim a single attempt. A caller that journals
        one intended append and then reconciles an ambiguous outcome by reading the Sheet back (the
        row-recovery executor) uses this instead, so its "one attempt, never retried" claim is
        true. Callers that treat the write as a plain idempotent range overwrite keep the retrying
        method.
        """
        return self.service.spreadsheets().values().update(
            spreadsheetId=spreadsheet_id,
            range=range_name,
            valueInputOption="RAW",
            body={"values": values},
        ).execute()

    def batch_update(self, spreadsheet_id: str, requests: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Apply one ordered, atomic `spreadsheets.batchUpdate`.

        No automatic transport retry is used: a retry after an ambiguous appendDimension response
        could expand the grid twice. The caller journals the intended request and classifies an
        exception as a rejected request (HTTP status present) or an unknown outcome.
        """
        if not requests:
            return {}
        return self.service.spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"requests": requests},
        ).execute()

    def batch_write_values_raw(self, spreadsheet_id: str, data: List[Dict[str, Any]]) -> Dict[str, Any]:
        if not data:
            return {}
        return self.service.spreadsheets().values().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"valueInputOption": "RAW", "data": data},
        ).execute(num_retries=3)
