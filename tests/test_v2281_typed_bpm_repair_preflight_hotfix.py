"""v2.2.8.1 mandatory acceptance & regression tests (Groups A-F).

Tests the typed BPM repair preflight hotfix through real production CLI/orchestration wiring
(``run_bpm_type_audit``, ``run_sheet_batches``, ``musicvault.__main__.main``) and the REAL
``SheetsService`` / ``ControlledSheetsService`` classes over an isolated, API-shaped Google Sheets
v4 discovery fake returning distinct ``userEnteredValue``, ``effectiveValue``, and ``formattedValue``.

Zero live network calls, zero live Sheet/Drive writes, and zero production IDs or credentials.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest

from musicvault.cli.v225 import (
    discover_sheet_queues,
    run_bpm_type_audit,
    run_sheet_batches,
)
from musicvault.config import Config
from musicvault.core.bpm_type_audit import audit_bpm_cell_types, build_bpm_type_repair_queue
from musicvault.core.sheet_batch_queue import (
    JOURNAL_NAME,
    approve_queue,
    batch_precondition,
    load_sqlite_sheet_records,
    observations_from_snapshot,
    verify_queue_integrity,
)
from musicvault.core.sheet_live import enrich_snapshot_raw_types, read_sheet_snapshot
from musicvault.core.sheets_sync import (
    APPLY_STATE_IN_PROGRESS,
    PreWriteRefusalError,
    _apply_cells,
    _reconcile_apply_cells,
    apply_marker_id,
    execute_approved_tracks_writes,
    rollback_sheets_manifest,
    serialize_cell_value,
)
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata
from musicvault.services.sheets import (
    ControlledSheetsService,
    SheetsService,
    parse_user_entered_value,
    read_cells_user_entered_grid,
)

HEADERS = [
    "Original Filename", "Source Folder", "Genre", "Subgenre", "BPM (full)", "Camelot Key",
    "Energy /10", "Filth /10", "Format", "Size (MB)", "Proposed Filename", "Processing Status",
    "Analysis Confidence", "Drive File URL", "Drive File ID", "Notes / Override",
    "Review Star", "Review Reasons", "BPM State", "Key State", "Genre State", "Subgenre State",
    "Metadata Lock JSON", "Metadata Evidence Summary", "Last Review UTC", "Review Status",
    "Secondary Influence", "User Genre", "Suggested Genre", "Genre Source", "Genre Sync State",
    "User Subgenre", "Suggested Subgenre", "Subgenre Source", "Subgenre Sync State",
]

_CELL_RE = re.compile(r"^([A-Z]+)(\d*)$")


def _col_idx(letters: str) -> int:
    n = 0
    for ch in letters.upper():
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _parse_a1(rng: str, default_max_row: int = 1) -> Tuple[str, int, int, int, int]:
    tab, body = rng.split("!", 1)
    tab = tab.strip()
    if tab.startswith("'") and tab.endswith("'"):
        tab = tab[1:-1].replace("''", "'")
    s, e = body.split(":", 1) if ":" in body else (body, body)
    if s.isdigit() and e.isdigit():
        return tab, int(s), int(e), 0, len(HEADERS) - 1
    sm, em = _CELL_RE.match(s), _CELL_RE.match(e)
    assert sm and em, f"Bad A1 range: {rng}"
    c0, r0 = _col_idx(sm.group(1)), int(sm.group(2) or 1)
    c1, r1 = _col_idx(em.group(1)), int(em.group(2) or max(default_max_row, r0))
    return tab, r0, r1, c0, c1


class _Executable:
    def __init__(self, fn: Callable[[], Any]):
        self._fn = fn

    def execute(self, num_retries: int = 0) -> Any:
        return self._fn()


class FakeGoogleSheetsV4ApiService:
    """API-shaped Google Sheets v4 discovery fake with distinct userEnteredValue/effectiveValue/formattedValue."""

    def __init__(self, *, tab: str = "Tracks"):
        self.default_tab = tab
        self.tabs: Dict[str, Dict[Tuple[int, int], Dict[str, Any]]] = {tab: {}}
        self.headers_by_tab: Dict[str, List[str]] = {tab: list(HEADERS)}
        self.max_row: Dict[str, int] = {tab: 1}
        self.protected_by_tab: Dict[str, List[Dict[str, Any]]] = {tab: []}
        self.wire_writes: List[Dict[str, Any]] = []
        self.grid_get_calls: List[Dict[str, Any]] = []
        # Fault injection knobs
        self.corrupt_bpm_to_string: bool = False
        self.corrupt_rollback_to_number: bool = False
        self.fail_next_write: Optional[Exception] = None
        self.fail_after_partial_writes: Optional[int] = None
        self.grid_read_error: Optional[Exception] = None
        self.metadata_read_error: Optional[Exception] = None
        self.strip_user_entered_value: bool = False
        self.grid_response_override: Optional[Callable[[List[str], str], Dict[str, Any]]] = None
        self.before_write_hook: Optional[Callable[[Dict[str, Any]], None]] = None
        self.after_write_hook: Optional[Callable[[Dict[str, Any]], None]] = None

    def ensure_tab(self, tab: str) -> None:
        self.tabs.setdefault(tab, {})
        self.headers_by_tab.setdefault(tab, list(HEADERS))
        self.max_row.setdefault(tab, 1)
        self.protected_by_tab.setdefault(tab, [])

    def set_cell_struct(
        self,
        row: int,
        col: int,
        *,
        user_entered: Optional[Dict[str, Any]] = None,
        effective: Optional[Dict[str, Any]] = None,
        formatted: Optional[str] = None,
        tab: Optional[str] = None,
    ) -> None:
        t = tab or self.default_tab
        self.ensure_tab(t)
        self.max_row[t] = max(self.max_row[t], row)
        struct: Dict[str, Any] = {}
        if user_entered is not None:
            struct["userEnteredValue"] = dict(user_entered)
        if effective is not None:
            struct["effectiveValue"] = dict(effective)
        if formatted is not None:
            struct["formattedValue"] = str(formatted)
        if struct:
            self.tabs[t][(row, col)] = struct
        else:
            self.tabs[t].pop((row, col), None)

    def set_raw(self, row: int, col: int, value: Any, *, tab: Optional[str] = None) -> None:
        t = tab or self.default_tab
        self.ensure_tab(t)
        self.max_row[t] = max(self.max_row[t], row)
        if value is None or value == "":
            self.tabs[t].pop((row, col), None)
        elif isinstance(value, bool):
            self.tabs[t][(row, col)] = {
                "userEnteredValue": {"boolValue": value},
                "effectiveValue": {"boolValue": value},
                "formattedValue": "TRUE" if value else "FALSE",
            }
        elif isinstance(value, (int, float)):
            fmt = str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)
            self.tabs[t][(row, col)] = {
                "userEnteredValue": {"numberValue": value},
                "effectiveValue": {"numberValue": value},
                "formattedValue": fmt,
            }
        elif isinstance(value, str) and value.startswith("="):
            # Formula renders as display string "167" with numeric effectiveValue 167!
            self.tabs[t][(row, col)] = {
                "userEnteredValue": {"formulaValue": value},
                "effectiveValue": {"numberValue": 167},
                "formattedValue": "167",
            }
        else:
            s = str(value)
            self.tabs[t][(row, col)] = {
                "userEnteredValue": {"stringValue": s},
                "effectiveValue": {"stringValue": s},
                "formattedValue": s,
            }

    def add_track_row(
        self,
        row: int,
        fid: str,
        name: str,
        *,
        bpm: Any = "",
        key: Any = "",
        genre: Any = "Hardstyle",
        subgenre: Any = "",
        note: Any = "untouched-note",
        bpm_state: Any = "",
        lock_json: Any = "",
        tab: Optional[str] = None,
    ) -> None:
        self.set_raw(row, 0, name, tab=tab)
        self.set_raw(row, 1, "Unsorted Import", tab=tab)
        self.set_raw(row, 2, genre, tab=tab)
        self.set_raw(row, 3, subgenre, tab=tab)
        self.set_raw(row, 4, bpm, tab=tab)
        self.set_raw(row, 5, key, tab=tab)
        self.set_raw(row, 14, fid, tab=tab)
        self.set_raw(row, 15, note, tab=tab)
        if bpm_state:
            self.set_raw(row, 18, bpm_state, tab=tab)
        if lock_json:
            self.set_raw(row, 22, lock_json, tab=tab)

    def uev(self, row: int, col: int, *, tab: Optional[str] = None) -> Dict[str, Any]:
        t = tab or self.default_tab
        return dict((self.tabs.get(t, {}).get((row, col)) or {}).get("userEnteredValue") or {})

    def _render(self, tab: str, r: int, c: int, mode: str) -> Any:
        if r == 1:
            hdrs = self.headers_by_tab.get(tab, HEADERS)
            return hdrs[c] if c < len(hdrs) else ""
        cd = self.tabs.get(tab, {}).get((r, c))
        if not cd:
            return ""
        uev = cd.get("userEnteredValue") or {}
        if mode == "FORMULA":
            if "formulaValue" in uev:
                return uev["formulaValue"]
            if "numberValue" in uev:
                return uev["numberValue"]
            if "boolValue" in uev:
                return uev["boolValue"]
            return uev.get("stringValue", "")
        if mode == "UNFORMATTED_VALUE":
            ev = cd.get("effectiveValue") or uev
            if "numberValue" in ev:
                return ev["numberValue"]
            if "boolValue" in ev:
                return ev["boolValue"]
            if "errorValue" in ev:
                return str(ev["errorValue"].get("type") or "#ERROR!")
            return ev.get("stringValue", "")
        return cd.get("formattedValue", "")

    def spreadsheets(self) -> "FakeGoogleSheetsV4ApiService":
        return self

    def values(self) -> "FakeGoogleSheetsV4ApiService":
        return self

    def get(self, spreadsheetId: str, **kwargs: Any) -> _Executable:
        rng_arg = kwargs.get("range")
        if rng_arg is not None:
            def _do_values_get():
                tab, r0, r1, c0, c1 = _parse_a1(rng_arg, self.max_row.get(self.default_tab, 1))
                mode = kwargs.get("valueRenderOption") or "FORMATTED_VALUE"
                rows = [
                    [self._render(tab, r, c, mode) for c in range(c0, c1 + 1)]
                    for r in range(r0, r1 + 1)
                ]
                return {"range": rng_arg, "values": rows}
            return _Executable(_do_values_get)

        def _do_spreadsheet_get():
            ranges = kwargs.get("ranges")
            include_grid = bool(kwargs.get("includeGridData", False))
            fields = str(kwargs.get("fields") or "")
            if include_grid and ranges:
                self.grid_get_calls.append({"ranges": list(ranges), "fields": fields})
                if self.grid_read_error is not None:
                    raise self.grid_read_error
                if self.grid_response_override is not None:
                    return self.grid_response_override(list(ranges), fields)
                by_tab: Dict[str, List[Tuple[int, int, int, int]]] = {}
                for rng in ranges:
                    tab, r0, r1, c0, c1 = _parse_a1(rng, self.max_row.get(self.default_tab, 1))
                    by_tab.setdefault(tab, []).append((r0, r1, c0, c1))
                sheets_out: List[Dict[str, Any]] = []
                for tab, spans in by_tab.items():
                    if tab not in self.tabs:
                        continue
                    data_blocks: List[Dict[str, Any]] = []
                    for r0, r1, c0, c1 in spans:
                        row_data = []
                        any_cell = False
                        for r in range(r0, r1 + 1):
                            vals = []
                            for c in range(c0, c1 + 1):
                                cd = self.tabs.get(tab, {}).get((r, c))
                                if cd:
                                    any_cell = True
                                    cell_out = dict(cd)
                                    if self.strip_user_entered_value or (fields and "userEnteredValue" not in fields):
                                        cell_out.pop("userEnteredValue", None)
                                    if fields and "effectiveValue" not in fields:
                                        cell_out.pop("effectiveValue", None)
                                    if fields and "formattedValue" not in fields:
                                        cell_out.pop("formattedValue", None)
                                    vals.append(cell_out)
                                else:
                                    vals.append({})
                            row_data.append({"values": vals})
                        block: Dict[str, Any] = {}
                        # Realistic protobuf JSON: emit nonzero startRow/startColumn, omit 0
                        if r0 - 1 > 0:
                            block["startRow"] = r0 - 1
                        if c0 > 0:
                            block["startColumn"] = c0
                        # Realistic sparse GridData: omit rowData when cell is completely empty
                        if any_cell:
                            block["rowData"] = row_data
                        data_blocks.append(block)
                    s_obj: Dict[str, Any] = {"data": data_blocks}
                    if not fields or "properties" in fields:
                        s_obj["properties"] = {"title": tab}
                    sheets_out.append(s_obj)
                return {"sheets": sheets_out}

            # Metadata call (no includeGridData)
            if self.metadata_read_error is not None:
                raise self.metadata_read_error
            sheets_meta = []
            for idx, tab in enumerate(self.tabs):
                entry: Dict[str, Any] = {
                    "properties": {
                        "sheetId": idx,
                        "title": tab,
                        "index": idx,
                        "gridProperties": {"rowCount": max(3000, self.max_row.get(tab, 1) + 10), "columnCount": len(HEADERS)},
                    }
                }
                if not fields or "protectedRanges" in fields:
                    entry["protectedRanges"] = list(self.protected_by_tab.get(tab) or [])
                sheets_meta.append(entry)
            return {"properties": {"title": "Sanitized MusicVault"}, "sheets": sheets_meta}

        return _Executable(_do_spreadsheet_get)

    def batchGet(self, spreadsheetId: str, ranges: List[str], valueRenderOption: Optional[str] = None) -> _Executable:
        def _do_batch_get():
            mode = valueRenderOption or "FORMATTED_VALUE"
            vrs = []
            for rng in ranges:
                tab, r0, r1, c0, c1 = _parse_a1(rng, self.max_row.get(self.default_tab, 1))
                rows = [
                    [self._render(tab, r, c, mode) for c in range(c0, c1 + 1)]
                    for r in range(r0, r1 + 1)
                ]
                vrs.append({"range": rng, "values": rows})
            return {"valueRanges": vrs}
        return _Executable(_do_batch_get)

    def batchUpdate(self, spreadsheetId: str, body: Dict[str, Any]) -> _Executable:
        def _do_batch_update():
            if self.before_write_hook is not None:
                self.before_write_hook(body)
            if self.fail_next_write is not None:
                exc = self.fail_next_write
                self.fail_next_write = None
                raise exc
            if "data" in body:
                # values.batchUpdate
                assert body.get("valueInputOption") == "RAW", f"Expected RAW, got {body.get('valueInputOption')}"
                self.wire_writes.append(json.loads(json.dumps(body)))
                data_items = list(body.get("data") or [])
                limit = self.fail_after_partial_writes
                for idx, item in enumerate(data_items):
                    if limit is not None and idx >= limit:
                        self.fail_after_partial_writes = None
                        raise RuntimeError("simulated connection drop mid-batchUpdate")
                    tab, r0, _r1, c0, _c1 = _parse_a1(item["range"], self.max_row.get(self.default_tab, 1))
                    val = item["values"][0][0]
                    if self.corrupt_bpm_to_string and c0 == 4 and type(val) is int:
                        self.set_raw(r0, c0, str(val), tab=tab)
                    elif self.corrupt_rollback_to_number and c0 == 4 and isinstance(val, str) and val.strip().isdigit():
                        self.set_raw(r0, c0, int(val.strip()), tab=tab)
                    else:
                        self.set_raw(r0, c0, val, tab=tab)
                if self.after_write_hook is not None:
                    self.after_write_hook(body)
                return {"responses": [{"updatedCells": len(data_items)}]}
            return {"replies": []}
        return _Executable(_do_batch_update)

    def wrap_services(self) -> Tuple[SheetsService, ControlledSheetsService]:
        """Return REAL production SheetsService + ControlledSheetsService backed by this API fake."""
        ro = SheetsService.__new__(SheetsService)
        ro.service = self
        ctrl = ControlledSheetsService.__new__(ControlledSheetsService)
        ctrl.service = self
        return ro, ctrl


def _make_env(tmp_path: Path, *, sheet_id: str = "SAN_SHEET_V2281") -> Tuple[Config, Database, Path]:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    export_dir = tmp_path / "exports"
    export_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / ".env").write_text(
        "SOURCE_FOLDER_ID=SAN_SRC_ROOT\n"
        "VAULT_FOLDER_ID=SAN_VAULT_ROOT\n"
        f"SHEET_ID={sheet_id}\n"
        "DRY_RUN=True\n"
        "TERMS_CLEARED_PROVIDERS=discogs\n"
        f"EXPORT_DIR={export_dir}\n",
        encoding="utf-8",
    )
    cfg = Config(config_dir=cfg_dir)
    db = Database(cfg.db_path)
    return cfg, db, export_dir


def _build_sanitized_2295_sheet(api: FakeGoogleSheetsV4ApiService) -> Dict[str, Any]:
    """Deterministic sanitized 2,295-row sheet: 28 numeric, 89 string (incl. E59/E96/E2131/E2138), 2,178 empty."""
    string_rows: Dict[int, str] = {59: "167", 96: "157", 2131: "160", 2138: "155"}
    cursor = 10
    while len(string_rows) < 89:
        if cursor not in string_rows:
            string_rows[cursor] = str(140 + (cursor % 35))
        cursor += 20
    numeric_rows: Dict[int, int] = {}
    n_cursor = 2
    while len(numeric_rows) < 28:
        if n_cursor not in string_rows:
            numeric_rows[n_cursor] = 150 + (n_cursor % 20)
        n_cursor += 1

    for row_num in range(2, 2297):
        fid = f"SAN_FID_{row_num:04d}"
        bpm_val: Any = ""
        if row_num in string_rows:
            bpm_val = string_rows[row_num]
        elif row_num in numeric_rows:
            bpm_val = numeric_rows[row_num]
        api.add_track_row(
            row_num,
            fid,
            f"Sanitized Track {row_num:04d}.wav",
            bpm=bpm_val,
            key="8A" if row_num % 7 == 0 else "",
            genre="Hardstyle",
            subgenre="Rawstyle" if row_num % 5 == 0 else "",
            note=f"note-{row_num}",
        )
    return {"string_rows": string_rows, "numeric_rows": numeric_rows}


def _seed_acoustic_track(db: Database, fid: str, name: str, *, bpm: float, key: str = "") -> None:
    t = Track(
        file_id=fid,
        name=name,
        parent_id="SAN_SRC_ROOT",
        metadata=TrackMetadata(
            artist="Sanitized Artist",
            title=name,
            duration=210.0,
            version="v1",
            identity_origin="embedded",
            identity_confidence="verified_embedded",
        ),
    )
    db.save_track(t)
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT INTO root_membership(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
            "VALUES ('source', 'SAN_SRC_ROOT', ?, 'SAN_SRC_ROOT', ?, 'scan1', 0) "
            "ON CONFLICT(role, root_id, file_id) DO NOTHING",
            (fid, json.dumps([name])),
        )
        conn.execute(
            "UPDATE tracks SET research_status='success', research_attempts=1, research_version='v1', "
            "research_incomplete=0 WHERE file_id=?",
            (fid,),
        )
        conn.execute(
            "INSERT OR REPLACE INTO acoustic_analyses("
            "file_id, content_version, status, raw_bpm, bpm, bpm_confidence, octave_corrected, "
            "bpm_prominence, bpm_window_spread, key, key_confidence, analyzer_version) "
            "VALUES (?, 'v1', 'completed', ?, ?, 'MEDIUM', 0, 0.5, 0.5, ?, ?, '2.2.0')",
            (fid, bpm, int(round(bpm)), key or None, "HIGH" if key else ""),
        )
    db.save_candidates(
        fid,
        [
            Candidate(
                provider="Local Acoustic DSP",
                source_family="local_acoustic",
                title=name,
                artists=["Sanitized Artist"],
                bpm=bpm,
                key=key or None,
                duration=210.0,
                verification="Duration supported",
                match_confidence="exact",
                content_version="v1",
                source_metadata={"key_confidence": "HIGH"} if key else {},
            )
        ],
    )


# ---------------------------------------------------------------------------
# GROUP A: Original 89-target reproduction + fixed 25/25/25/14 preflight & lifecycle
# ---------------------------------------------------------------------------


def test_A1_89_target_display_only_refusal_vs_fixed_real_sheets_service_lifecycle(tmp_path, capsys):
    cfg, db, exp_dir = _make_env(tmp_path)
    api = FakeGoogleSheetsV4ApiService()
    _build_sanitized_2295_sheet(api)
    ro_svc, ctrl_svc = api.wrap_services()

    # Step 1: Audit + prepare via real SheetsService (zero writes!)
    audit_res = run_bpm_type_audit(cfg, db, propose_repair=True, export=True, sheets_override=ro_svc)
    assert api.wire_writes == []
    assert audit_res["audit"]["type_inspection_method"] == "user_entered_value"
    assert audit_res["audit"]["rows_audited"] == 2295
    assert audit_res["audit"]["counts"]["numeric_integer"] == 28
    assert audit_res["audit"]["counts"]["string_integer"] == 89
    assert audit_res["audit"]["counts"]["empty"] == 2178

    queue = audit_res["repair_queue"]
    qpath = Path(audit_res["repair_queue_path"])
    assert queue["status"] == "queued"
    assert queue["type_only_repair"] is True
    assert verify_queue_integrity(queue)["valid"] is True
    assert [(b["batch_id"], b["row_count"]) for b in queue["batches"]] == [
        ("bpm_type_repair-b001", 25),
        ("bpm_type_repair-b002", 25),
        ("bpm_type_repair-b003", 25),
        ("bpm_type_repair-b004", 14),
    ]

    # Queue discovery finds bpm_type_repair_queue_*.json cleanly
    discovered = discover_sheet_queues(exp_dir)
    assert any(item["path"] == qpath and item["compatible"] is True for item in discovered["queues"])

    # Step 2: Preview exposes exact IDs, ranges, filenames from snapshot, string->number & canonical_bpm
    capsys.readouterr()
    run_sheet_batches(cfg, db, action="preview", queue_path=qpath, batch_id="bpm_type_repair-b001")
    prev_out = capsys.readouterr().out
    assert "SAN_FID_0059 row 59 Sanitized Track 0059.wav" in prev_out
    assert "'167' (string) -> '167' (number)" in prev_out
    assert "canonical_bpm=167" in prev_out

    # Step 3: Approve batch 1 with exact queue digest
    run_sheet_batches(
        cfg,
        db,
        action="approve",
        queue_path=qpath,
        confirm_sha256=queue["queue_sha256"],
        batch_id="bpm_type_repair-b001",
    )

    # Step 4: Prove display-only reader STILL fails closed (reproducing the exact original 25/25/25/14 unknown refusal!)
    class DisplayOnlyReader:
        def fetch_header_row(self, sid: str, rng: str = "Tracks!1:1"):
            return ro_svc.fetch_header_row(sid, rng)

        def fetch_master_rows(self, sid: str, rng: str = "Tracks!A2:AI"):
            return ro_svc.fetch_master_rows(sid, rng)

    refused = run_sheet_batches(
        cfg,
        db,
        action="run",
        queue_path=qpath,
        batch_id="bpm_type_repair-b001",
        sheets_override=DisplayOnlyReader(),
        executor_override=ctrl_svc,
    )
    assert refused["status"] == "held"
    assert refused["executions"] == []
    assert refused["held"][0]["refusal_category"] == "raw_type_unavailable"
    assert [(bid, pc["status"], pc["counts"]) for bid, pc in refused["preconditions"].items()] == [
        ("bpm_type_repair-b001", "unreadable", {"expected_before": 0, "expected_after": 0, "other": 0, "unknown": 25}),
        ("bpm_type_repair-b002", "unreadable", {"expected_before": 0, "expected_after": 0, "other": 0, "unknown": 25}),
        ("bpm_type_repair-b003", "unreadable", {"expected_before": 0, "expected_after": 0, "other": 0, "unknown": 25}),
        ("bpm_type_repair-b004", "unreadable", {"expected_before": 0, "expected_after": 0, "other": 0, "unknown": 14}),
    ]
    assert refused["resume"]["totals"] == {"stale": 4}
    assert refused["reconciled"]["counts"]["not_attempted_rows"] == 89
    assert api.wire_writes == []
    # Proven pre-write refusal MUST leave ZERO started or uncertain SQLite records!
    assert load_sqlite_sheet_records(db) == []

    # Step 5: With REAL fixed SheetsService, all 89 cells classify expected_before in 25/25/25/14!
    rec_before = run_sheet_batches(cfg, db, action="reconcile", queue_path=qpath, sheets_override=ro_svc)
    assert [(bid, pc["status"], pc["counts"]) for bid, pc in rec_before["preconditions"].items()] == [
        ("bpm_type_repair-b001", "ready", {"expected_before": 25, "expected_after": 0, "other": 0, "unknown": 0}),
        ("bpm_type_repair-b002", "ready", {"expected_before": 25, "expected_after": 0, "other": 0, "unknown": 0}),
        ("bpm_type_repair-b003", "ready", {"expected_before": 25, "expected_after": 0, "other": 0, "unknown": 0}),
        ("bpm_type_repair-b004", "ready", {"expected_before": 14, "expected_after": 0, "other": 0, "unknown": 0}),
    ]
    assert rec_before["resume"]["totals"] == {"pending": 4}

    # Step 6: Execute approved batch 1, readback verify, reconcile, and repeat-run (0 writes!)
    run1 = run_sheet_batches(
        cfg,
        db,
        action="run",
        queue_path=qpath,
        batch_id="bpm_type_repair-b001",
        sheets_override=ro_svc,
        executor_override=ctrl_svc,
    )
    assert run1["status"] == "executed"
    assert run1["executions"][0]["status"] == "applied_verified"
    assert run1["executions"][0]["verification"]["type_verified"] is True
    assert run1["executions"][0]["verification"]["identity_verified"] is True
    assert run1["resume"]["totals"] == {"pending": 3, "skipped_already_verified": 1}
    assert run1["reconciled"]["counts"]["verified_rows"] == 25
    assert run1["reconciled"]["counts"]["uncertain_rows"] == 0

    writes_after_1 = len(api.wire_writes)
    rep1 = run_sheet_batches(
        cfg,
        db,
        action="run",
        queue_path=qpath,
        batch_id="bpm_type_repair-b001",
        sheets_override=ro_svc,
        executor_override=ctrl_svc,
    )
    assert rep1["executions"][0]["status"] == "skipped_already_verified"
    assert len(api.wire_writes) == writes_after_1


# ---------------------------------------------------------------------------
# GROUP B: 3-cell pilot repair, exact integer payload, invariance, mixed/already-numeric, whitespace raw string
# ---------------------------------------------------------------------------


def test_B1_small_3_cell_exact_id_repair_integer_payload_invariance_and_zero_write_repeat(tmp_path):
    cfg, db, _ = _make_env(tmp_path)
    api = FakeGoogleSheetsV4ApiService()
    _build_sanitized_2295_sheet(api)
    ro_svc, ctrl_svc = api.wrap_services()

    # Snapshot every unrelated cell before mutation
    unrelated_before = {
        (r, c): dict(struct)
        for (r, c), struct in api.tabs["Tracks"].items()
        if not (c == 4 and r in (59, 2131, 2138))
    }

    # Exact-ID selection with 3 valid string IDs + 1 ineligible (already numeric SAN_FID_0002) + 1 missing
    audit_res = run_bpm_type_audit(
        cfg,
        db,
        propose_repair=True,
        selected_file_ids=["SAN_FID_0059", "SAN_FID_2138", "SAN_FID_2131", "SAN_FID_0002", "SAN_FID_MISSING"],
        label="bpm_repair_pilot",
        sheets_override=ro_svc,
    )
    q = audit_res["repair_queue"]
    qpath = Path(audit_res["repair_queue_path"])
    assert q["status"] == "queued"
    assert q["counts"]["rows"] == 3
    assert q["batches"][0]["file_ids"] == ["SAN_FID_0059", "SAN_FID_2131", "SAN_FID_2138"]
    inelig = {x["file_id"]: x["reason"] for x in q.get("ineligible_selected_ids") or []}
    assert inelig == {"SAN_FID_0002": "numeric_integer", "SAN_FID_MISSING": "missing_from_sheet"}

    run_sheet_batches(
        cfg, db, action="approve", queue_path=qpath, confirm_sha256=q["queue_sha256"], batch_id="bpm_repair_pilot-b001"
    )
    res = run_sheet_batches(
        cfg,
        db,
        action="run",
        queue_path=qpath,
        batch_id="bpm_repair_pilot-b001",
        sheets_override=ro_svc,
        executor_override=ctrl_svc,
    )
    assert res["status"] == "executed"
    assert res["executions"][0]["status"] == "applied_verified"
    assert res["executions"][0]["verification"]["type_verified"] is True

    # Exact wire payload: valueInputOption == RAW and Python int (NOT str/bool/float)
    assert len(api.wire_writes) == 1
    body = api.wire_writes[0]
    assert body["valueInputOption"] == "RAW"
    written = {d["range"]: d["values"][0][0] for d in body["data"]}
    assert written == {"Tracks!E59": 167, "Tracks!E2131": 160, "Tracks!E2138": 155}
    assert all(type(v) is int for v in written.values())

    # Raw storage confirmed numberValue
    assert api.uev(59, 4) == {"numberValue": 167}
    assert api.uev(2131, 4) == {"numberValue": 160}
    assert api.uev(2138, 4) == {"numberValue": 155}

    # Unrelated cells 100% invariant!
    unrelated_after = {
        (r, c): dict(struct)
        for (r, c), struct in api.tabs["Tracks"].items()
        if not (c == 4 and r in (59, 2131, 2138))
    }
    assert unrelated_after == unrelated_before

    # Post-pilot audit counts: 28->31 numeric, 89->86 string, 2178 empty unchanged
    after_audit = run_bpm_type_audit(cfg, db, sheets_override=ro_svc)["audit"]["counts"]
    assert after_audit["numeric_integer"] == 31
    assert after_audit["string_integer"] == 86
    assert after_audit["empty"] == 2178

    # Repeat run -> zero writes
    rep = run_sheet_batches(
        cfg,
        db,
        action="run",
        queue_path=qpath,
        batch_id="bpm_repair_pilot-b001",
        sheets_override=ro_svc,
        executor_override=ctrl_svc,
    )
    assert rep["executions"][0]["status"] == "skipped_already_verified"
    assert len(api.wire_writes) == 1


def test_B2_already_numeric_mixed_states_and_exact_original_raw_string_rollback(tmp_path):
    cfg, db, _ = _make_env(tmp_path)
    api = FakeGoogleSheetsV4ApiService()
    api.add_track_row(2, "FID_A", "Track A.wav", bpm="167")
    api.add_track_row(3, "FID_B", "Track B.wav", bpm="155")
    api.add_track_row(4, "FID_WS", "Track WS.wav", bpm=" 160 ")  # leading/trailing whitespace raw string
    ro_svc, ctrl_svc = api.wrap_services()

    # Subcase 1: All already numeric without verified record -> held as already_applied/uncertain, 0 writes
    a1 = run_bpm_type_audit(cfg, db, propose_repair=True, selected_file_ids=["FID_A"], sheets_override=ro_svc)
    q1, qp1 = a1["repair_queue"], Path(a1["repair_queue_path"])
    run_sheet_batches(cfg, db, action="approve", queue_path=qp1, confirm_sha256=q1["queue_sha256"], batch_id=q1["batches"][0]["batch_id"])
    api.set_raw(2, 4, 167)  # already numeric externally
    r1 = run_sheet_batches(cfg, db, action="run", queue_path=qp1, batch_id=q1["batches"][0]["batch_id"], sheets_override=ro_svc, executor_override=ctrl_svc)
    assert r1["status"] == "held"
    assert r1["preconditions"][q1["batches"][0]["batch_id"]]["status"] == "already_applied"
    assert api.wire_writes == []

    # Subcase 2: Mixed state (FID_A numeric 167, FID_B string "155") -> held partial_after, 0 writes
    api.set_raw(2, 4, "167")
    a2 = run_bpm_type_audit(cfg, db, propose_repair=True, selected_file_ids=["FID_A", "FID_B"], sheets_override=ro_svc)
    q2, qp2 = a2["repair_queue"], Path(a2["repair_queue_path"])
    run_sheet_batches(cfg, db, action="approve", queue_path=qp2, confirm_sha256=q2["queue_sha256"], batch_id=q2["batches"][0]["batch_id"])
    api.set_raw(2, 4, 167)  # now mixed: E2 numeric, E3 string
    r2 = run_sheet_batches(cfg, db, action="run", queue_path=qp2, batch_id=q2["batches"][0]["batch_id"], sheets_override=ro_svc, executor_override=ctrl_svc)
    assert r2["status"] == "held"
    assert r2["preconditions"][q2["batches"][0]["batch_id"]]["status"] == "partial_after"
    assert r2["preconditions"][q2["batches"][0]["batch_id"]]["counts"] == {
        "expected_before": 1, "expected_after": 1, "other": 0, "unknown": 0
    }
    assert api.wire_writes == []

    # Direct executor check: an already-numeric matching cell is NOT rewritten
    from musicvault.core.sheet_batch_queue import batch_payload

    direct_payload = batch_payload(q2, q2["batches"][0])
    direct_res = execute_approved_tracks_writes(cfg, db, ctrl_svc, direct_payload, direct_payload["preview_sha256"])
    assert direct_res["status"] == "applied_verified"
    assert direct_res["cells_updated"] == 1
    assert [d["range"] for d in api.wire_writes[-1]["data"]] == ["Tracks!E3"]

    # Subcase 3: Exact original raw string " 160 " preserved through repair and restored verbatim on rollback!
    a3 = run_bpm_type_audit(cfg, db, propose_repair=True, selected_file_ids=["FID_WS"], sheets_override=ro_svc)
    q3, qp3 = a3["repair_queue"], Path(a3["repair_queue_path"])
    assert q3["batches"][0]["rows"][0]["cell_writes"][0]["before"] == " 160 "
    assert q3["batches"][0]["rows"][0]["cell_writes"][0]["after"] == "160"
    run_sheet_batches(cfg, db, action="approve", queue_path=qp3, confirm_sha256=q3["queue_sha256"], batch_id=q3["batches"][0]["batch_id"])
    r3 = run_sheet_batches(cfg, db, action="run", queue_path=qp3, batch_id=q3["batches"][0]["batch_id"], sheets_override=ro_svc, executor_override=ctrl_svc)
    assert r3["executions"][0]["status"] == "applied_verified"
    assert api.uev(4, 4) == {"numberValue": 160}

    rb3 = run_sheet_batches(
        cfg, db, action="rollback", queue_path=qp3, confirm_sha256=q3["queue_sha256"],
        batch_id=q3["batches"][0]["batch_id"], executor_override=ctrl_svc,
    )
    assert rb3["results"][0]["status"] == "rolled_back"
    assert rb3["results"][0]["verification"]["type_verified"] is True
    assert api.uev(4, 4) == {"stringValue": " 160 "}


# ---------------------------------------------------------------------------
# GROUP C: Rollback safety, wrong-type readback, uncertain/partial API outcome, no display certification
# ---------------------------------------------------------------------------


def test_C1_rollback_verifies_raw_string_restore_and_refuses_value_or_id_change(tmp_path):
    cfg, db, _ = _make_env(tmp_path)
    api = FakeGoogleSheetsV4ApiService()
    api.add_track_row(2, "FID_R1", "Rollback 1.wav", bpm="167")
    api.add_track_row(3, "FID_R2", "Rollback 2.wav", bpm="155")
    ro_svc, ctrl_svc = api.wrap_services()

    audit_res = run_bpm_type_audit(cfg, db, propose_repair=True, sheets_override=ro_svc)
    q, qp = audit_res["repair_queue"], Path(audit_res["repair_queue_path"])
    bid = q["batches"][0]["batch_id"]
    run_sheet_batches(cfg, db, action="approve", queue_path=qp, confirm_sha256=q["queue_sha256"], batch_id=bid)
    res = run_sheet_batches(cfg, db, action="run", queue_path=qp, batch_id=bid, sheets_override=ro_svc, executor_override=ctrl_svc)
    manifest_id = res["executions"][0]["execution"]["manifest_id"]
    assert api.uev(2, 4) == {"numberValue": 167}
    assert api.uev(3, 4) == {"numberValue": 155}

    # Refusal 1: Value changed after write -> refuse rollback, 0 writes
    writes_before = len(api.wire_writes)
    api.set_raw(2, 4, 168)
    with pytest.raises(RuntimeError, match="edited after the apply"):
        rollback_sheets_manifest(cfg, db, ctrl_svc, manifest_id)
    assert len(api.wire_writes) == writes_before
    api.set_raw(2, 4, 167)

    # Refusal 2: Drive File ID changed / row moved after write -> refuse rollback, 0 writes
    api.set_raw(2, 14, "FID_DIFFERENT")
    with pytest.raises(RuntimeError, match="Drive File ID mismatch"):
        rollback_sheets_manifest(cfg, db, ctrl_svc, manifest_id)
    assert len(api.wire_writes) == writes_before
    api.set_raw(2, 14, "FID_R1")

    # Refusal 3: Corrupt transport keeps numberValue on rollback -> MUST NOT verify by display equality!
    api.corrupt_rollback_to_number = True
    bad_rb = rollback_sheets_manifest(cfg, db, ctrl_svc, manifest_id)
    assert bad_rb["status"] == "rolled_back_verification_mismatch"
    assert bad_rb["verification"]["type_mismatch_count"] == 2
    assert bad_rb["verification"]["mismatched_cells"][0]["reason"] == "type_mismatch"
    assert api.uev(2, 4) == {"numberValue": 167}

    # Now clean rollback restores exact stringValue and verifies raw_type == "string"!
    api.corrupt_rollback_to_number = False
    ok_rb = run_sheet_batches(
        cfg, db, action="rollback", queue_path=qp, confirm_sha256=q["queue_sha256"],
        batch_id=bid, executor_override=ctrl_svc,
    )
    assert ok_rb["results"][0]["status"] == "rolled_back"
    assert ok_rb["results"][0]["verification"]["status"] == "verified"
    assert ok_rb["results"][0]["verification"]["type_verified"] is True
    assert api.uev(2, 4) == {"stringValue": "167"}
    assert api.uev(3, 4) == {"stringValue": "155"}


def test_C2_wrong_type_readback_uncertain_partial_and_crash_recovery_never_certify_by_display_equality(tmp_path):
    cfg, db, _ = _make_env(tmp_path)
    api = FakeGoogleSheetsV4ApiService()
    api.add_track_row(2, "FID_W1", "Wrong Type.wav", bpm="160")
    api.add_track_row(3, "FID_P1", "Partial 1.wav", bpm="167")
    api.add_track_row(4, "FID_P2", "Partial 2.wav", bpm="155")
    api.add_track_row(5, "FID_P3", "Partial 3.wav", bpm="158")
    ro_svc, ctrl_svc = api.wrap_services()

    # Subcase 1: Injected wrong-type readback (writes string "160" despite expected number 160)
    api.corrupt_bpm_to_string = True
    a1 = run_bpm_type_audit(cfg, db, propose_repair=True, selected_file_ids=["FID_W1"], label="wt", sheets_override=ro_svc)
    q1, qp1 = a1["repair_queue"], Path(a1["repair_queue_path"])
    run_sheet_batches(cfg, db, action="approve", queue_path=qp1, confirm_sha256=q1["queue_sha256"], batch_id="wt-b001")
    r1 = run_sheet_batches(cfg, db, action="run", queue_path=qp1, batch_id="wt-b001", sheets_override=ro_svc, executor_override=ctrl_svc)
    assert r1["status"] == "held"
    assert r1["executions"][0]["status"] == "applied_verification_mismatch"
    assert r1["executions"][0]["verification"]["type_mismatch_count"] == 1
    assert r1["executions"][0]["verification"]["mismatched_cells"][0]["reason"] == "type_mismatch"
    assert api.uev(2, 4) == {"stringValue": "160"}
    api.corrupt_bpm_to_string = False

    # Subcase 2: Uncertain/partial API write (1 of 3 written before connection reset) -> recovery classifies partial_or_conflicting
    a2 = run_bpm_type_audit(cfg, db, propose_repair=True, selected_file_ids=["FID_P1", "FID_P2", "FID_P3"], label="part", sheets_override=ro_svc)
    q2, qp2 = a2["repair_queue"], Path(a2["repair_queue_path"])
    run_sheet_batches(cfg, db, action="approve", queue_path=qp2, confirm_sha256=q2["queue_sha256"], batch_id="part-b001")
    api.fail_after_partial_writes = 1
    r2 = run_sheet_batches(cfg, db, action="run", queue_path=qp2, batch_id="part-b001", sheets_override=ro_svc, executor_override=ctrl_svc)
    assert r2["status"] == "held"
    assert r2["executions"][0]["status"] == "uncertain"
    assert api.uev(3, 4) == {"numberValue": 167}
    assert api.uev(4, 4) == {"stringValue": "155"}
    assert api.uev(5, 4) == {"stringValue": "158"}

    rec2 = run_sheet_batches(cfg, db, action="recover", queue_path=qp2, batch_id="part-b001", sheets_override=ro_svc)
    assert rec2["status"] == "partial_or_conflicting"
    assert rec2["recovery"]["retry_allowed"] is False
    assert rec2["recovery"]["replay_allowed"] is False
    assert rec2["recovery"]["evidence"]["cell_counts"] == {
        "expected_before": 2, "expected_after": 1, "other": 0, "unknown": 0
    }

    # Subcase 3: Executor crash-reconciliation (_reconcile_apply_cells) CANNOT certify string "160" as complete!
    repair_cells = _apply_cells(q1["batches"][0]["rows"], [])
    reconciled_repair = _reconcile_apply_cells(ctrl_svc, cfg.sheet_id, repair_cells)
    assert reconciled_repair["status"] == "pending"  # still string "160", NOT "complete"!

    # Subcase 4: Normal numeric BPM fill ("", "160", value_type="number") with string "160" in Sheet -> drifted/unknown, NOT complete!
    fill_cell = [{
        "range": "Tracks!E2", "row_num": 2, "col_index_0": 4,
        "before": "", "after": "160", "value_type": "number",
        "before_value_type": "empty", "field": "bpm", "type_only_repair": False, "kind": "cell",
    }]
    reconciled_fill = _reconcile_apply_cells(ctrl_svc, cfg.sheet_id, fill_cell)
    assert reconciled_fill["status"] == "unknown"
    assert reconciled_fill["drifted_cells"][0]["reason"] == "type_mismatch"


# ---------------------------------------------------------------------------
# GROUP D: Negative cases (GridData edge cases, permissions, identity, locks, protection, tampering, freshness)
# ---------------------------------------------------------------------------


def test_D1_grid_data_sparse_nonzero_offsets_missing_data_permission_error_and_tab_mismatch(tmp_path):
    cfg, db, _ = _make_env(tmp_path)
    api = FakeGoogleSheetsV4ApiService()
    api.add_track_row(59, "FID_59", "Track 59.wav", bpm="167")
    api.add_track_row(60, "FID_60", "Track 60.wav", bpm="")
    ro_svc, ctrl_svc = api.wrap_services()

    # 1. Nonzero offset block (startRow=50, startColumn=2) + sparse trailing empty cell at row 60!
    def _offset_sparse_response(ranges, fields):
        rows = [{} for _ in range(11)]
        # Row 59 is index 58 - 50 = 8; col E (4) is offset 4 - 2 = 2
        rows[8] = {"values": [{}, {}, {"userEnteredValue": {"stringValue": "167"}, "effectiveValue": {"stringValue": "167"}, "formattedValue": "167"}]}
        # Row 60 (index 9) has sparse omitted values (confirmed empty)
        rows[9] = {}
        return {
            "sheets": [{
                "properties": {"title": "Tracks"},
                "data": [{"startRow": 50, "startColumn": 2, "rowData": rows}],
            }]
        }

    api.grid_response_override = _offset_sparse_response
    parsed = ro_svc.read_cells_user_entered(cfg.sheet_id, ["Tracks!E59", "Tracks!E60"])
    assert parsed["Tracks!E59"]["raw_type"] == "string"
    assert parsed["Tracks!E59"]["raw_value"] == "167"
    assert parsed["Tracks!E60"]["raw_type"] == "empty"

    # 2. Out-of-bounds offset (startRow=65 for E59) -> unknown, NEVER empty or string!
    api.grid_response_override = lambda ranges, fields: {
        "sheets": [{"properties": {"title": "Tracks"}, "data": [{"startRow": 65, "startColumn": 4, "rowData": [{"values": [{"userEnteredValue": {"stringValue": "167"}}]}]}]}]
    }
    oob = ro_svc.read_cells_user_entered(cfg.sheet_id, ["Tracks!E59"])
    assert oob["Tracks!E59"]["raw_type"] == "unknown"

    # 3. Missing data blocks (data=[]) or stripped userEnteredValue with formattedValue="167" -> unknown!
    api.grid_response_override = lambda ranges, fields: {"sheets": [{"properties": {"title": "Tracks"}, "data": []}]}
    assert ro_svc.read_cells_user_entered(cfg.sheet_id, ["Tracks!E59"])["Tracks!E59"]["raw_type"] == "unknown"

    api.grid_response_override = None
    api.strip_user_entered_value = True
    stripped = ro_svc.read_cells_user_entered(cfg.sheet_id, ["Tracks!E59"])
    assert stripped["Tracks!E59"]["raw_type"] == "unknown"
    api.strip_user_entered_value = False

    # 4. Tab mismatch in GridData (OtherTab returned when Tracks requested) -> unknown!
    api.grid_response_override = lambda ranges, fields: {
        "sheets": [{"properties": {"title": "OtherTab"}, "data": [{"startRow": 58, "startColumn": 4, "rowData": [{"values": [{"userEnteredValue": {"stringValue": "167"}}]}]}]}]
    }
    assert ro_svc.read_cells_user_entered(cfg.sheet_id, ["Tracks!E59"])["Tracks!E59"]["raw_type"] == "unknown"
    api.grid_response_override = None

    # Prepare clean queue before injecting permission error at run time
    a_ok = run_bpm_type_audit(cfg, db, propose_repair=True, sheets_override=ro_svc)
    q, qp = a_ok["repair_queue"], Path(a_ok["repair_queue_path"])
    bid = q["batches"][0]["batch_id"]
    run_sheet_batches(cfg, db, action="approve", queue_path=qp, confirm_sha256=q["queue_sha256"], batch_id=bid)

    # 5. Permission error (HTTP 403) during raw grid read -> audit fails closed AND run refuses with transport_failure!
    api.grid_read_error = PermissionError("HTTP 403 Forbidden: insufficient Sheets scope")
    bad_audit = audit_bpm_cell_types(ro_svc, cfg.sheet_id)
    assert bad_audit["status"] == "read_failed"
    assert bad_audit["string_integer_cells"] == []

    refused = run_sheet_batches(cfg, db, action="run", queue_path=qp, batch_id=bid, sheets_override=ro_svc, executor_override=ctrl_svc)
    assert refused["status"] == "held"
    assert refused["executions"] == []
    assert refused["held"][0]["refusal_category"] == "transport_failure"
    assert api.wire_writes == []
    assert load_sqlite_sheet_records(db) == []


def test_D2_negative_protection_locks_types_identity_tampering_stale_approval_and_per_batch_freshness(tmp_path):
    cfg, db, _ = _make_env(tmp_path)
    api = FakeGoogleSheetsV4ApiService()
    # Eligible cells
    api.add_track_row(2, "FID_OK1", "OK 1.wav", bpm="167")
    api.add_track_row(3, "FID_OK2", "OK 2.wav", bpm="155")
    # Ineligible cells (must ALL be excluded by audit!)
    api.add_track_row(4, "FID_PROT", "Protected.wav", bpm="160")
    api.protected_by_tab["Tracks"].append({"range": {"startRowIndex": 3, "endRowIndex": 4, "startColumnIndex": 4, "endColumnIndex": 5}})
    api.add_track_row(5, "FID_DBLOCK", "DB Lock.wav", bpm="160")
    db.set_manual_field_lock("FID_DBLOCK", "bpm", "160", source="manual")
    api.add_track_row(6, "FID_SHLOCK", "Sheet Lock.wav", bpm="160", bpm_state="USER_LOCKED")
    api.add_track_row(7, "FID_FORM", "Formula.wav", bpm="=167")
    api.add_track_row(8, "FID_BOOL", "Bool.wav", bpm=True)
    api.add_track_row(9, "FID_ERR", "Error.wav", bpm="")
    api.set_cell_struct(9, 4, user_entered={"errorValue": {"type": "VALUE"}}, effective={"errorValue": {"type": "VALUE"}}, formatted="#VALUE!")
    api.add_track_row(10, "FID_FLOAT", "Float.wav", bpm="")
    # Distinct formattedValue ("168") vs numberValue (167.5)!
    api.set_cell_struct(10, 4, user_entered={"numberValue": 167.5}, effective={"numberValue": 167.5}, formatted="168")
    api.add_track_row(11, "FID_STRFLT", "Str Float.wav", bpm="167.5")
    api.add_track_row(12, "FID_DUP", "Dup 1.wav", bpm="160")
    api.add_track_row(13, "FID_DUP", "Dup 2.wav", bpm="160")
    ro_svc, ctrl_svc = api.wrap_services()

    audit = audit_bpm_cell_types(ro_svc, cfg.sheet_id, db=db)
    assert audit["status"] == "ok"
    assert [c["file_id"] for c in audit["string_integer_cells"]] == ["FID_OK1", "FID_OK2"]
    assert audit["counts"]["protected"] == 1
    assert audit["counts"]["manual_locked"] == 2
    assert audit["counts"]["formula"] == 1
    assert audit["counts"]["numeric_float"] == 1
    assert audit["counts"]["string_non_integer"] == 1
    assert audit["counts"]["other"] == 2  # bool + error
    assert "FID_DUP" in audit["snapshot"]["duplicates"]

    # Prepare 2 single-row batches (max_rows=1) to test all post-prepare mutations & per-batch freshness!
    a_res = run_bpm_type_audit(cfg, db, propose_repair=True, max_rows=1, label="neg", sheets_override=ro_svc)
    q, qp = a_res["repair_queue"], Path(a_res["repair_queue_path"])
    assert len(q["batches"]) == 2
    run_sheet_batches(cfg, db, action="approve", queue_path=qp, confirm_sha256=q["queue_sha256"], batch_id="neg-b001")

    # 1. Reordered row (row 2 now carries FID_OTHER with SAME BPM "167"!) -> identity_mismatch!
    api.set_raw(2, 14, "FID_OTHER")
    r_id = run_sheet_batches(cfg, db, action="run", queue_path=qp, batch_id="neg-b001", sheets_override=ro_svc, executor_override=ctrl_svc)
    assert r_id["status"] == "held" and r_id["held"][0]["refusal_category"] == "identity_mismatch"
    assert api.wire_writes == []
    api.set_raw(2, 14, "FID_OK1")

    # 2. Duplicate ID introduced after prepare -> identity_mismatch!
    api.add_track_row(14, "FID_OK1", "Dup After.wav", bpm="167")
    r_dup = run_sheet_batches(cfg, db, action="run", queue_path=qp, batch_id="neg-b001", sheets_override=ro_svc, executor_override=ctrl_svc)
    assert r_dup["status"] == "held" and r_dup["held"][0]["refusal_category"] == "identity_mismatch"
    api.tabs["Tracks"] = {k: v for k, v in api.tabs["Tracks"].items() if k[0] != 14}
    api.max_row["Tracks"] = 13

    # 3. Cell protected after prepare -> protected!
    api.protected_by_tab["Tracks"].append({"range": {"startRowIndex": 1, "endRowIndex": 2, "startColumnIndex": 4, "endColumnIndex": 5}})
    r_prot = run_sheet_batches(cfg, db, action="run", queue_path=qp, batch_id="neg-b001", sheets_override=ro_svc, executor_override=ctrl_svc)
    assert r_prot["status"] == "held" and r_prot["held"][0]["refusal_category"] == "protected"
    api.protected_by_tab["Tracks"].pop()

    # 4. DB manual lock added after prepare -> manual_locked!
    db.set_manual_field_lock("FID_OK1", "bpm", "167", source="manual")
    r_lock = run_sheet_batches(cfg, db, action="run", queue_path=qp, batch_id="neg-b001", sheets_override=ro_svc, executor_override=ctrl_svc)
    assert r_lock["status"] == "held" and r_lock["held"][0]["refusal_category"] == "manual_locked"
    db.clear_manual_field_lock("FID_OK1", "bpm")

    # 5. Live BPM changed ("167" -> "169") -> stale_or_changed_value!
    api.set_raw(2, 4, "169")
    r_chg = run_sheet_batches(cfg, db, action="run", queue_path=qp, batch_id="neg-b001", sheets_override=ro_svc, executor_override=ctrl_svc)
    assert r_chg["status"] == "held" and r_chg["held"][0]["refusal_category"] == "stale_or_changed_value"
    api.set_raw(2, 4, "167")

    # 6. Approval digest mismatch & tampered queue (different canonical BPM & non-BPM field)
    with pytest.raises(RuntimeError, match="does not match this queue"):
        run_sheet_batches(cfg, db, action="approve", queue_path=qp, confirm_sha256="0" * 64, batch_id="neg-b001")

    raw_q = json.loads(qp.read_text(encoding="utf-8"))
    raw_q["queue"]["batches"][0]["rows"][0]["cell_writes"][0]["after"] = "170"
    tampered_p = tmp_path / "tampered_bpm.json"
    tampered_p.write_text(json.dumps(raw_q), encoding="utf-8")
    with pytest.raises(RuntimeError, match="integrity verification"):
        run_sheet_batches(cfg, db, action="run", queue_path=tampered_p, batch_id="neg-b001", sheets_override=ro_svc, executor_override=ctrl_svc)

    # 7. Stale approval (approval pointing to wrong queue_sha256)
    appr_path = qp.with_name(qp.stem + ".approval.json")
    orig_appr_bytes = appr_path.read_bytes()
    stale_appr = json.loads(orig_appr_bytes.decode("utf-8"))
    stale_appr["queue_sha256"] = "f" * 64
    appr_path.write_text(json.dumps(stale_appr), encoding="utf-8")
    with pytest.raises(RuntimeError, match="different queue digest"):
        run_sheet_batches(cfg, db, action="run", queue_path=qp, batch_id="neg-b001", sheets_override=ro_svc, executor_override=ctrl_svc)
    appr_path.write_bytes(orig_appr_bytes)

    # 8. No controlled transport (executor unavailable) -> refused, 0 writes
    import musicvault.cli.v225 as v225_mod

    orig_resolve = v225_mod._resolve_controlled_sheets
    v225_mod._resolve_controlled_sheets = lambda c, o=None: None
    try:
        with pytest.raises(RuntimeError, match="controlled Sheets transport is required"):
            run_sheet_batches(cfg, db, action="run", queue_path=qp, batch_id="neg-b001", sheets_override=ro_svc)
    finally:
        v225_mod._resolve_controlled_sheets = orig_resolve

    assert api.wire_writes == []
    assert load_sqlite_sheet_records(db) == []

    # 9. Freshness immediately before EACH batch: approve BOTH b001 & b002; mutate b002 DURING b001's write!
    both_appr = approve_queue(q, queue_sha256=q["queue_sha256"], batch_ids=["neg-b001", "neg-b002"])
    appr_path.write_text(json.dumps(both_appr, sort_keys=True, indent=2), encoding="utf-8")

    def _mutate_b002_after_b001(_body):
        api.set_raw(3, 4, "199")  # Drift b002 right after b001 writes!
        api.after_write_hook = None

    api.after_write_hook = _mutate_b002_after_b001
    res_fresh = run_sheet_batches(
        cfg, db, action="resume", queue_path=qp, max_batches=2, sheets_override=ro_svc, executor_override=ctrl_svc
    )
    assert len(res_fresh["executions"]) == 1
    assert res_fresh["executions"][0]["batch_id"] == "neg-b001"
    assert res_fresh["executions"][0]["status"] == "applied_verified"
    assert res_fresh["held"][0]["batch_id"] == "neg-b002"
    assert res_fresh["held"][0]["refusal_category"] == "stale_or_changed_value"
    assert api.uev(2, 4) == {"numberValue": 167}
    assert api.uev(3, 4) == {"stringValue": "199"}  # b002 was NOT overwritten!


# ---------------------------------------------------------------------------
# GROUP E: Full 4-batch 89-cell isolated simulation & non-interference across workstreams
# ---------------------------------------------------------------------------


def test_E1_full_four_batch_89_repair_simulation_exact_counts_and_non_staleness(tmp_path):
    cfg, db, _ = _make_env(tmp_path)
    api = FakeGoogleSheetsV4ApiService()
    _build_sanitized_2295_sheet(api)
    ro_svc, ctrl_svc = api.wrap_services()

    # Record every musical BPM display value & every non-BPM cell across all 2,295 rows
    musical_bpm_before = {r: api._render("Tracks", r, 4, "FORMATTED_VALUE") for r in range(2, 2297)}
    non_bpm_before = {
        (r, c): dict(struct) for (r, c), struct in api.tabs["Tracks"].items() if c != 4
    }

    audit0 = run_bpm_type_audit(cfg, db, propose_repair=True, sheets_override=ro_svc)
    q, qp = audit0["repair_queue"], Path(audit0["repair_queue_path"])
    assert audit0["audit"]["counts"]["numeric_integer"] == 28
    assert audit0["audit"]["counts"]["string_integer"] == 89
    assert audit0["audit"]["counts"]["empty"] == 2178

    # Batch 1 standalone
    run_sheet_batches(cfg, db, action="approve", queue_path=qp, confirm_sha256=q["queue_sha256"], batch_id="bpm_type_repair-b001")
    r1 = run_sheet_batches(cfg, db, action="run", queue_path=qp, batch_id="bpm_type_repair-b001", sheets_override=ro_svc, executor_override=ctrl_svc)
    assert r1["executions"][0]["status"] == "applied_verified"
    assert r1["reconciled"]["counts"]["uncertain_rows"] == 0
    c1 = run_bpm_type_audit(cfg, db, sheets_override=ro_svc)["audit"]["counts"]
    assert (c1["numeric_integer"], c1["string_integer"], c1["empty"]) == (53, 64, 2178)

    # Approve batches 2 & 3 together and resume: proves batch 3 does NOT go stale solely because batch 2 changed other cells!
    appr_23 = approve_queue(q, queue_sha256=q["queue_sha256"], batch_ids=["bpm_type_repair-b002", "bpm_type_repair-b003"])
    qp.with_name(qp.stem + ".approval.json").write_text(json.dumps(appr_23, sort_keys=True, indent=2), encoding="utf-8")
    r2 = run_sheet_batches(cfg, db, action="resume", queue_path=qp, max_batches=1, sheets_override=ro_svc, executor_override=ctrl_svc)
    assert r2["executions"][0]["batch_id"] == "bpm_type_repair-b002"
    assert r2["executions"][0]["status"] == "applied_verified"
    assert r2["reconciled"]["counts"]["uncertain_rows"] == 0
    c2 = run_bpm_type_audit(cfg, db, sheets_override=ro_svc)["audit"]["counts"]
    assert (c2["numeric_integer"], c2["string_integer"], c2["empty"]) == (78, 39, 2178)

    r3 = run_sheet_batches(cfg, db, action="resume", queue_path=qp, max_batches=1, sheets_override=ro_svc, executor_override=ctrl_svc)
    assert r3["executions"][0]["batch_id"] == "bpm_type_repair-b003"
    assert r3["executions"][0]["status"] == "applied_verified"
    assert r3["reconciled"]["counts"]["uncertain_rows"] == 0
    c3 = run_bpm_type_audit(cfg, db, sheets_override=ro_svc)["audit"]["counts"]
    assert (c3["numeric_integer"], c3["string_integer"], c3["empty"]) == (103, 14, 2178)

    # Batch 4 final
    run_sheet_batches(cfg, db, action="approve", queue_path=qp, confirm_sha256=q["queue_sha256"], batch_id="bpm_type_repair-b004")
    r4 = run_sheet_batches(cfg, db, action="run", queue_path=qp, batch_id="bpm_type_repair-b004", sheets_override=ro_svc, executor_override=ctrl_svc)
    assert r4["executions"][0]["status"] == "applied_verified"
    assert r4["reconciled"]["counts"]["verified_rows"] == 89
    assert r4["reconciled"]["counts"]["uncertain_rows"] == 0
    assert r4["resume"]["totals"] == {"skipped_already_verified": 4}
    c4 = run_bpm_type_audit(cfg, db, sheets_override=ro_svc)["audit"]["counts"]
    assert (c4["numeric_integer"], c4["string_integer"], c4["empty"]) == (117, 0, 2178)

    # Zero musical BPM changes & zero unrelated cell mutations!
    musical_bpm_after = {r: api._render("Tracks", r, 4, "FORMATTED_VALUE") for r in range(2, 2297)}
    non_bpm_after = {
        (r, c): dict(struct) for (r, c), struct in api.tabs["Tracks"].items() if c != 4
    }
    assert musical_bpm_after == musical_bpm_before
    assert non_bpm_after == non_bpm_before

    # Rerun produces zero writes
    writes_total = len(api.wire_writes)
    assert writes_total == 4
    rep = run_sheet_batches(cfg, db, action="run", queue_path=qp, batch_id="bpm_type_repair-b004", sheets_override=ro_svc, executor_override=ctrl_svc)
    assert rep["executions"][0]["status"] == "skipped_already_verified"
    assert len(api.wire_writes) == writes_total


# ---------------------------------------------------------------------------
# GROUP F: Regular 3-track numeric BPM fill pilot + legacy recovery + CLI smoke
# ---------------------------------------------------------------------------


def test_F1_regular_three_track_numeric_bpm_fill_pilot_legacy_recovery_and_workstream_isolation(tmp_path):
    cfg, db, exp_dir = _make_env(tmp_path)
    api = FakeGoogleSheetsV4ApiService()
    # Baseline before the 3-track fill pilot: 25 numeric, 89 string, 2,181 empty (including E891, E1861, E1845)
    info = _build_sanitized_2295_sheet(api)
    # Convert 3 of the 28 numeric rows back to empty so we have exact 25 numeric / 89 string / 2,181 empty
    for r in sorted(info["numeric_rows"])[:3]:
        api.set_raw(r, 4, "")
    # Ensure E891, E1861, E1845 are empty blank BPM cells with sanitized IDs & acoustic BPM candidates
    pilot_targets = [
        (891, "SAN_PILOT_891", "Pilot Track A.wav", 130.0),
        (1861, "SAN_PILOT_1861", "Pilot Track B.wav", 160.0),
        (1845, "SAN_PILOT_1845", "Pilot Track C.wav", 158.0),
    ]
    for r_num, fid, name, bpm in pilot_targets:
        api.add_track_row(r_num, fid, name, bpm="", key="", genre="Hardstyle", subgenre="", note="pilot-note")
        _seed_acoustic_track(db, fid, name, bpm=bpm, key="8A")

    ro_svc, ctrl_svc = api.wrap_services()
    pre_counts = run_bpm_type_audit(cfg, db, sheets_override=ro_svc)["audit"]["counts"]
    assert (pre_counts["numeric_integer"], pre_counts["string_integer"], pre_counts["empty"]) == (25, 89, 2181)

    # Seed a legacy unresolved JSONL 'started' record touching those 3 IDs (must be retained byte-for-byte!)
    legacy_journal = exp_dir / JOURNAL_NAME
    legacy_line = json.dumps(
        {
            "batch_id": "legacy_pilot-b001",
            "digest": "a" * 64,
            "file_ids": [fid for _, fid, _, _ in pilot_targets],
            "spreadsheet_id": cfg.sheet_id,
            "state": "started",
            "tab": "Tracks",
            "utc": "2026-12-09T18:06:00.000000Z",
        },
        sort_keys=True,
    ) + "\n"
    legacy_journal.write_text(legacy_line, encoding="utf-8")
    legacy_sha_before = hashlib.sha256(legacy_journal.read_bytes()).hexdigest()

    # Step 1: Prepare fresh BPM-only fill-only pilot queue -> blocked by legacy record until recovered!
    prep = run_sheet_batches(
        cfg,
        db,
        action="prepare",
        fields=["bpm"],
        fill_only=True,
        selected_file_ids=[fid for _, fid, _, _ in pilot_targets],
        label="bpm_fill_pilot",
        sheets_override=ro_svc,
    )
    q, qp = prep["queue"], Path(prep["queue_path"])
    assert q["counts"]["rows"] == 3
    assert q["counts"]["cells"] == 3

    # Read-only recover classifies all 3 as not_written, persists durable SQLite recovery, preserves legacy JSONL!
    rec = run_sheet_batches(cfg, db, action="recover", queue_path=qp, batch_id="bpm_fill_pilot-b001", sheets_override=ro_svc)
    assert rec["status"] == "not_written"
    assert rec["recovery"]["retry_allowed"] is True
    assert hashlib.sha256(legacy_journal.read_bytes()).hexdigest() == legacy_sha_before

    # Step 2: Fresh prepare & approval after recovery executes cleanly!
    prep2 = run_sheet_batches(
        cfg,
        db,
        action="prepare",
        fields=["bpm"],
        fill_only=True,
        selected_file_ids=[fid for _, fid, _, _ in pilot_targets],
        label="bpm_fill_pilot",
        sheets_override=ro_svc,
    )
    q2, qp2 = prep2["queue"], Path(prep2["queue_path"])
    run_sheet_batches(cfg, db, action="approve", queue_path=qp2, confirm_sha256=q2["queue_sha256"], batch_id="bpm_fill_pilot-b001")
    run_res = run_sheet_batches(
        cfg, db, action="run", queue_path=qp2, batch_id="bpm_fill_pilot-b001",
        sheets_override=ro_svc, executor_override=ctrl_svc,
    )
    assert run_res["status"] == "executed"
    assert run_res["executions"][0]["status"] == "applied_verified"
    assert run_res["executions"][0]["verification"]["type_verified"] is True
    assert run_res["reconciled"]["counts"]["verified_rows"] == 3
    assert run_res["reconciled"]["counts"]["uncertain_rows"] == 0

    # Raw numberValue readback confirmed; non-BPM Key column untouched!
    assert api.uev(891, 4) == {"numberValue": 130}
    assert api.uev(1861, 4) == {"numberValue": 160}
    assert api.uev(1845, 4) == {"numberValue": 158}
    assert api.uev(891, 5) == {}
    assert api.uev(891, 15) == {"stringValue": "pilot-note"}

    # Counts rose 25 -> 28 numeric, 2181 -> 2178 empty, 89 string unchanged!
    post_counts = run_bpm_type_audit(cfg, db, sheets_override=ro_svc)["audit"]["counts"]
    assert (post_counts["numeric_integer"], post_counts["string_integer"], post_counts["empty"]) == (28, 89, 2178)

    # Repeat-run skips already verified with 0 writes; read-only reconcile succeeds; legacy JSONL untouched!
    writes_after = len(api.wire_writes)
    rep = run_sheet_batches(
        cfg, db, action="run", queue_path=qp2, batch_id="bpm_fill_pilot-b001",
        sheets_override=ro_svc, executor_override=ctrl_svc,
    )
    assert rep["executions"][0]["status"] == "skipped_already_verified"
    assert len(api.wire_writes) == writes_after
    rec_after = run_sheet_batches(cfg, db, action="reconcile", queue_path=qp2, sheets_override=ro_svc)
    assert rec_after["reconciled"]["counts"]["verified_rows"] == 3
    assert hashlib.sha256(legacy_journal.read_bytes()).hexdigest() == legacy_sha_before


def test_F2_unit_parse_user_entered_value_contract():
    assert parse_user_entered_value(None)["raw_type"] == "unknown"
    assert parse_user_entered_value({})["raw_type"] == "empty"
    assert parse_user_entered_value({"formattedValue": "167"})["raw_type"] == "unknown"
    assert parse_user_entered_value({"effectiveValue": {"numberValue": 167}, "formattedValue": "167"})["raw_type"] == "unknown"
    assert parse_user_entered_value({"userEnteredValue": {"stringValue": " 167 "}, "formattedValue": "167"})["raw_value"] == " 167 "
    assert parse_user_entered_value({"userEnteredValue": {"numberValue": 167.0}})["raw_value"] == 167
    assert parse_user_entered_value({"userEnteredValue": {"numberValue": 167.5}})["raw_value"] == 167.5
    assert parse_user_entered_value({"userEnteredValue": {"boolValue": True}})["raw_type"] == "bool"
    assert parse_user_entered_value({"userEnteredValue": {"errorValue": {"type": "REF"}}})["raw_type"] == "error"
    assert parse_user_entered_value({"userEnteredValue": {"formulaValue": "=160"}})["raw_type"] == "formula"
    with pytest.raises(PreWriteRefusalError):
        serialize_cell_value(True, field="bpm", value_type="number")
    with pytest.raises(PreWriteRefusalError):
        serialize_cell_value("167.5", field="bpm", value_type="number")
    v = serialize_cell_value("167", field="bpm", value_type="number")
    assert type(v) is int and v == 167


def test_E2_preflight_failure_in_repair_does_not_block_unrelated_numeric_fill_or_parent_routing(tmp_path):
    from musicvault.core.manual_state import build_manual_snapshot
    from musicvault.core.parent_route_batch import build_parent_route_batch_plan

    cfg, db, _ = _make_env(tmp_path)
    api = FakeGoogleSheetsV4ApiService()
    api.add_track_row(2, "FID_STR_FAIL", "Repair Fail.wav", bpm="167")
    api.add_track_row(3, "FID_FILL_OK", "Fill OK.wav", bpm="")
    api.add_track_row(4, "FID_ROUTE_OK", "Route OK.wav", bpm=150, genre="Hardstyle")
    _seed_acoustic_track(db, "FID_FILL_OK", "Fill OK.wav", bpm=154.0)
    _seed_acoustic_track(db, "FID_ROUTE_OK", "Route OK.wav", bpm=150.0)
    db.save_candidates(
        "FID_ROUTE_OK",
        [
            Candidate(
                provider="Discogs release",
                source_family="discogs",
                title="Route OK.wav",
                artists=["Sanitized Artist"],
                genre=["Hardstyle"],
                duration=210.0,
                verification="Duration supported",
                match_confidence="exact",
                content_version="v1",
            )
        ],
    )
    ro_svc, ctrl_svc = api.wrap_services()

    # Workstream 1: Type-only repair for FID_STR_FAIL fails preflight after cell becomes protected
    a_res = run_bpm_type_audit(cfg, db, propose_repair=True, selected_file_ids=["FID_STR_FAIL"], sheets_override=ro_svc)
    q_rep, qp_rep = a_res["repair_queue"], Path(a_res["repair_queue_path"])
    run_sheet_batches(cfg, db, action="approve", queue_path=qp_rep, confirm_sha256=q_rep["queue_sha256"], batch_id=q_rep["batches"][0]["batch_id"])
    api.protected_by_tab["Tracks"].append({"range": {"startRowIndex": 1, "endRowIndex": 2, "startColumnIndex": 4, "endColumnIndex": 5}})
    refused = run_sheet_batches(
        cfg, db, action="run", queue_path=qp_rep, batch_id=q_rep["batches"][0]["batch_id"],
        sheets_override=ro_svc, executor_override=ctrl_svc,
    )
    assert refused["status"] == "held"
    assert refused["held"][0]["refusal_category"] == "protected"
    assert api.wire_writes == []

    # Workstream 2: Independent numeric BPM fill on FID_FILL_OK succeeds unimpeded!
    prep_fill = run_sheet_batches(
        cfg, db, action="prepare", fields=["bpm"], fill_only=True,
        selected_file_ids=["FID_FILL_OK"], label="fill_indep", sheets_override=ro_svc,
    )
    qf, qpf = prep_fill["queue"], Path(prep_fill["queue_path"])
    run_sheet_batches(cfg, db, action="approve", queue_path=qpf, confirm_sha256=qf["queue_sha256"], batch_id="fill_indep-b001")
    res_fill = run_sheet_batches(
        cfg, db, action="run", queue_path=qpf, batch_id="fill_indep-b001",
        sheets_override=ro_svc, executor_override=ctrl_svc,
    )
    assert res_fill["status"] == "executed"
    assert res_fill["executions"][0]["status"] == "applied_verified"
    assert api.uev(3, 4) == {"numberValue": 154}

    # Workstream 3: Independent parent routing plan for FID_ROUTE_OK succeeds unimpeded!
    class _FakeDrive:
        def get_children_folders(self, parent_id: str):
            return {"Hardstyle": ["HS_VAULT_DIR"]} if parent_id == "SAN_VAULT_ROOT" else {}

        def inspect_file(self, file_id: str):
            return {"id": file_id, "name": "Route OK.wav", "parents": ["SAN_SRC_ROOT"], "trashed": False}

    manual_snap = build_manual_snapshot(db, sheets=ro_svc, spreadsheet_id=cfg.sheet_id)
    route_plan = build_parent_route_batch_plan(
        cfg, db, _FakeDrive(), scope="source", max_items=10, manual_snapshot=manual_snap,
        field_level_eligibility=True, enforce_licensing=True,
    )
    assert route_plan["counts"]["eligible"] == 1
    assert any(item["file_id"] == "FID_ROUTE_OK" for item in route_plan.get("items") or [])


def test_F3_cli_main_exact_id_repair_wiring_and_menu_64_exact_id_option(tmp_path, monkeypatch, capsys):
    import musicvault.__main__ as cli_main
    import musicvault.cli.commands as cli_cmds
    import musicvault.cli.menu as menu
    import musicvault.cli.v225 as v225_mod

    cfg, db, _ = _make_env(tmp_path)
    api = FakeGoogleSheetsV4ApiService()
    api.add_track_row(59, "SAN_FID_0059", "Track 59.wav", bpm="167")
    api.add_track_row(96, "SAN_FID_0096", "Track 96.wav", bpm="157")
    api.add_track_row(2138, "SAN_FID_2138", "Track 2138.wav", bpm="155")
    ro_svc, ctrl_svc = api.wrap_services()

    monkeypatch.setenv("MUSICVAULT_CONFIG_DIR", str(cfg.config_dir))
    monkeypatch.setenv("MUSICVAULT_DEFAULT_EXPORT_DIR", str(tmp_path / "exports"))
    monkeypatch.setattr(cli_cmds, "_resolve_sheets_service", lambda c, o=None: o or ro_svc)
    monkeypatch.setattr(v225_mod, "_resolve_controlled_sheets", lambda c, o=None: o or ctrl_svc)

    # Real CLI main() entry point: bpm-type-audit --propose-repair with exact --file-id selection (2 of 3)
    capsys.readouterr()
    rc = cli_main.main(
        ["bpm-type-audit", "--propose-repair", "--file-id", "SAN_FID_0059", "--file-id", "SAN_FID_2138"]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "Type-only repair queue: 2 rows in 1 batch(es)" in out
    qfiles = sorted((tmp_path / "exports").glob("bpm_type_repair_queue_*.json"))
    assert len(qfiles) == 1
    qdata = json.loads(qfiles[0].read_text(encoding="utf-8"))["queue"]
    assert qdata["batches"][0]["file_ids"] == ["SAN_FID_0059", "SAN_FID_2138"]

    # Real CLI main() preview -> approve -> run -> reconcile
    assert cli_main.main(["sheet-batches", "--action", "preview", "--queue-path", str(qfiles[0]), "--batch-id", "bpm_type_repair-b001"]) == 0
    prev = capsys.readouterr().out
    assert "Track 59.wav" in prev and "'167' (string) -> '167' (number)" in prev
    assert cli_main.main(["sheet-batches", "--action", "approve", "--queue-path", str(qfiles[0]), "--confirm-sha256", qdata["queue_sha256"], "--batch-id", "bpm_type_repair-b001"]) == 0
    assert cli_main.main(["sheet-batches", "--action", "run", "--queue-path", str(qfiles[0]), "--batch-id", "bpm_type_repair-b001"]) == 0
    run_out = capsys.readouterr().out
    assert "Status: applied_verified  rows=2 cells=2" in run_out
    assert "type_verified=True" in run_out
    # E59 & E2138 repaired; E96 untouched!
    assert api.uev(59, 4) == {"numberValue": 167}
    assert api.uev(2138, 4) == {"numberValue": 155}
    assert api.uev(96, 4) == {"stringValue": "157"}

    # Menu option 64 exact-ID wiring (no accidental widening!)
    menu_calls = []
    monkeypatch.setattr(menu, "run_bpm_type_audit", lambda c, d, **kw: menu_calls.append(kw) or {})
    monkeypatch.setattr(menu, "_confirm", lambda *a, **kw: True)
    monkeypatch.setattr(menu, "_yes", lambda *a, **kw: False)
    monkeypatch.setattr(menu, "_ask", lambda *a, **kw: "SAN_FID_0059, SAN_FID_2138")
    monkeypatch.setattr(menu, "_pause", lambda *a, **kw: None)
    # Invoke choice 64 directly via menu loop (one iteration then "0")
    choices = iter(["64", "0"])
    monkeypatch.setattr("builtins.input", lambda *a: next(choices))
    menu.main_menu(cfg, db)
    assert len(menu_calls) == 1
    assert menu_calls[0]["propose_repair"] is True
    assert menu_calls[0]["selected_file_ids"] == ["SAN_FID_0059", "SAN_FID_2138"]

