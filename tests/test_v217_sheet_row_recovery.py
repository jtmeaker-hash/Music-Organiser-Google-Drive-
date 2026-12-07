"""v2.1.7 P0B: missing ``Tracks`` row recovery is additive, digest-bound and fail-closed.

The double below models the parts of the Sheets API this operation depends on:

* every read is range-checked against the live grid;
* ``write_values_raw`` writes only inside the grid and rejects an out-of-grid range;
* a failed write can fail *before* applying (rejected) or *after* (ambiguous transport outcome);
* validation rules are reported per row, so covering new rows is observable.

No network, credentials or real spreadsheet identifiers are used.
"""
from __future__ import annotations

import copy
import json
import re
from contextlib import closing
from types import SimpleNamespace

import pytest

from musicvault.config import Config
from musicvault.core.inventory import scan_root
from musicvault.core.sheet_row_recovery import (
    ROW_RECOVERY_HARD_CAP_ITEMS,
    SHEET_ROW_RECOVERY_MODE,
    SHEET_ROW_RECOVERY_VERSION,
    build_row_recovery_plan,
    compute_row_recovery_sha256,
    execute_row_recovery_plan,
)
from musicvault.db import Database
from musicvault.models import TrackMetadata

SPREADSHEET_ID = "fake-spreadsheet"
TAB = "Tracks"


class FakeHttpError(Exception):
    def __init__(self, status: int, message: str):
        self.status = status
        self.resp = SimpleNamespace(status=status)
        super().__init__(f"HTTP {status}: {message}")


def _col_index(letters: str) -> int:
    index = 0
    for ch in letters:
        index = index * 26 + (ord(ch) - 64)
    return index - 1


def _letter(index: int) -> str:
    result = ""
    idx = max(1, int(index) + 1)
    while idx:
        idx, rem = divmod(idx - 1, 26)
        result = chr(65 + rem) + result
    return result


def _headers(width: int = 35):
    headers = [""] * width
    headers[0], headers[1], headers[14] = "Title", "Artist", "Drive ID"
    headers[27], headers[31] = "User Genre", "User Subgenre"
    return headers


def _row(title: str, artist: str, file_id: str, width: int = 35):
    row = [""] * width
    row[0], row[1], row[14] = title, artist, file_id
    return row


class RowRecoverySheets:
    def __init__(
        self,
        headers,
        rows,
        *,
        row_count=None,
        sheet_id=777,
        fail_read=False,
        metadata_failure=None,
        validation_covered=True,
    ):
        self.headers = [str(h or "") for h in headers]
        self.rows = [list(r) for r in rows]
        self.column_count = len(self.headers)
        self.row_count = int(row_count) if row_count is not None else max(60, len(self.rows) + 40)
        self.sheet_id = int(sheet_id)
        self.fail_read = fail_read
        self.metadata_failure = metadata_failure
        self.validation_covered = validation_covered
        self.reads = []
        self.writes = []
        self.write_count = 0
        self.fail_write = None
        self.fail_write_after_commit = False
        self.batch_updates = []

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
        end_row_index = int(end_row) if end_row else self.row_count
        return start_row_index, end_row_index, start_col, end_col

    def _grid(self):
        return (
            f"Max rows: {self.row_count}, max columns: {self.column_count}"
        )

    # -- reads ---------------------------------------------------------------------------------
    def read_values(self, spreadsheet_id, range_name, value_render_option=None):
        self.reads.append(range_name)
        if self.fail_read:
            raise FakeHttpError(503, "backend unavailable")
        start_row, end_row, start_col, end_col = self._parse(range_name)
        if start_col < 0 or end_col > self.column_count or start_row < 0 or end_row > self.row_count:
            raise FakeHttpError(400, f"Range ({TAB}!{range_name}) exceeds grid limits. {self._grid()}")
        out = []
        for row_index in range(start_row, end_row):
            if row_index == 0:
                row = [self.headers[i] if i < len(self.headers) else "" for i in range(start_col, end_col)]
            else:
                source = self.rows[row_index - 1] if 0 <= row_index - 1 < len(self.rows) else []
                row = [str(source[i]) if i < len(source) else "" for i in range(start_col, end_col)]
            while row and not row[-1]:
                row.pop()
            out.append(row)
        while out and not any(out[-1]):
            out.pop()
        return out

    def fetch_header_row(self, spreadsheet_id, range_name=f"{TAB}!1:1"):
        rows = self.read_values(spreadsheet_id, range_name)
        return rows[0] if rows else []

    def fetch_master_rows(self, spreadsheet_id, range_name=f"{TAB}!A2:AA"):
        return self.read_values(spreadsheet_id, range_name)

    def get_spreadsheet_metadata(self, spreadsheet_id):
        if self.metadata_failure is not None:
            raise self.metadata_failure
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

    def read_data_validation_span(self, spreadsheet_id, sheet_title, a1_range):
        start_row, end_row, start_col, end_col = self._parse(a1_range)
        rule = {"condition": {"type": "ONE_OF_LIST", "values": []}} if self.validation_covered else None
        return {
            "a1_range": a1_range,
            "start_row": start_row,
            "start_column": start_col,
            "rows": [{"row": row + 1, "rule": copy.deepcopy(rule)} for row in range(start_row, end_row)],
            "rows_returned": max(0, end_row - start_row),
        }

    # -- writes --------------------------------------------------------------------------------
    def write_values_raw(self, spreadsheet_id, range_name, values):
        self.write_count += 1
        self.writes.append({"range": range_name, "values": copy.deepcopy(values)})
        if self.fail_write is not None:
            raise self.fail_write
        start_row, end_row, start_col, end_col = self._parse(range_name)
        if end_row > self.row_count or end_col > self.column_count:
            raise FakeHttpError(400, f"Range ({TAB}!{range_name}) exceeds grid limits. {self._grid()}")
        if end_row - start_row < len(values):
            raise FakeHttpError(400, "write payload does not fit the requested range")
        for offset, payload in enumerate(values):
            row_index = start_row + offset
            while len(self.rows) < row_index - 1:
                self.rows.append([])
            row = self.rows[row_index - 1] if row_index - 1 < len(self.rows) else []
            while len(row) < self.column_count:
                row.append("")
            for col_offset, value in enumerate(payload):
                if start_col + col_offset < len(row):
                    row[start_col + col_offset] = str(value)
            if row_index - 1 < len(self.rows):
                self.rows[row_index - 1] = row
            else:
                self.rows.append(row)
        if self.fail_write_after_commit:
            raise TimeoutError("socket timeout after the request was accepted")
        return {"updatedRange": range_name, "updatedRows": len(values)}


class FakeDrive:
    def __init__(self, items):
        self.items = [dict(i) for i in items]

    def scan_inventory(self, root):
        for item in self.items:
            if root in item["parents"]:
                yield {
                    "id": item["id"],
                    "name": item["name"],
                    "parents": list(item["parents"]),
                    "scanned_parent": root,
                    "md5Checksum": "v1",
                }


def _setup(tmp_path, *, source=(), vault=(), sheet_rows=(), headers=None, **sheet_kwargs):
    config = Config(tmp_path)
    config.set("SHEET_ID", SPREADSHEET_ID)
    config.set("SOURCE_FOLDER_ID", "SRC_ROOT")
    config.set("VAULT_FOLDER_ID", "VAULT_ROOT")
    config.set("DRY_RUN", "False")
    db = Database(config.db_path)
    items = [
        {"id": fid, "name": f"{artist} - {title}.flac", "parents": ["SRC_ROOT"]}
        for fid, title, artist in source
    ] + [
        {"id": fid, "name": f"{artist} - {title}.flac", "parents": ["VAULT_ROOT"]}
        for fid, title, artist in vault
    ]
    drive = FakeDrive(items)
    if source:
        scan_root(db, drive, "SRC_ROOT", "source")
    if vault:
        scan_root(db, drive, "VAULT_ROOT", "destination")
    for fid, title, artist in list(source) + list(vault):
        db.update_hydration_result(
            fid,
            "success",
            "v1",
            method="filename_hint",
            metadata=TrackMetadata(version="v1", artist=artist, title=title, duration=180.0),
        )
    sheets = RowRecoverySheets(headers or _headers(), sheet_rows, **sheet_kwargs)
    return config, db, sheets


def _ids(items):
    return {item["file_id"] for item in items}


def test_preview_plans_every_missing_id_across_source_and_vault_without_writing(tmp_path):
    source = [
        ("SRC_A_000001", "Alpha", "Artist One"),
        ("SRC_B_000002", "Bravo", "Artist Two"),
        ("SRC_C_000003", "Charlie", "Artist Three"),
    ]
    vault = [("VLT_A_000004", "Delta", "Artist Four"), ("VLT_B_000005", "Echo", "Artist Five")]
    config, db, sheets = _setup(
        tmp_path,
        source=source,
        vault=vault,
        sheet_rows=[_row("Alpha", "Artist One", "SRC_A_000001")],
    )
    plan = build_row_recovery_plan(config, db, sheets, scope="all")

    assert plan["mode"] == SHEET_ROW_RECOVERY_MODE
    assert plan["version"] == SHEET_ROW_RECOVERY_VERSION
    assert plan["move_authorized"] is False and plan["executable"] is False
    assert plan["status"] == "preview"
    assert _ids(plan["items"]) == {"SRC_B_000002", "SRC_C_000003", "VLT_A_000004", "VLT_B_000005"}
    assert sheets.write_count == 0 and sheets.writes == []
    assert plan["expected_row_count"] == 4
    assert [item["target_row"] for item in plan["items"]] == [3, 4, 5, 6]
    assert plan["target_range"] == f"'{TAB}'!A3:O6"
    for item in plan["items"]:
        assert item["row_values"][14] == item["file_id"]
        assert item["row_values"][0] == item["title"]
        assert item["row_values"][1] == item["artist"]
        assert item["provenance"]["drive_id"] == "inventory:track.file_id"
    assert plan["counts"]["inventory"]["tracks"] == 5
    assert plan["counts"]["inventory"]["source"] == 3
    assert plan["counts"]["inventory"]["vault"] == 2
    assert plan["counts"]["inventory"]["both"] == 0


def test_scope_is_explicit_and_deduplicated(tmp_path):
    source = [("SRC_A_000001", "Alpha", "Artist One")]
    vault = [("VLT_A_000004", "Delta", "Artist Four")]
    config, db, sheets = _setup(tmp_path, source=source, vault=vault, sheet_rows=[])

    vault_plan = build_row_recovery_plan(config, db, sheets, scope="vault")
    assert _ids(vault_plan["items"]) == {"VLT_A_000004"}

    source_plan = build_row_recovery_plan(config, db, sheets, scope="source")
    assert _ids(source_plan["items"]) == {"SRC_A_000001"}

    all_plan = build_row_recovery_plan(config, db, sheets, scope="all")
    assert _ids(all_plan["items"]) == {"SRC_A_000001", "VLT_A_000004"}
    # An explicit out-of-scope request is reported, never silently included.
    scoped = build_row_recovery_plan(config, db, sheets, scope="vault", file_ids=["SRC_A_000001"])
    assert scoped["items"] == []
    assert scoped["holds"][0]["reason"] == "out_of_scope"


def test_noop_when_every_inventory_id_is_already_indexed(tmp_path):
    source = [("SRC_A_000001", "Alpha", "Artist One")]
    config, db, sheets = _setup(
        tmp_path, source=source, sheet_rows=[_row("Alpha", "Artist One", "SRC_A_000001")]
    )
    plan = build_row_recovery_plan(config, db, sheets, scope="all")
    assert plan["status"] == "noop"
    assert plan["items"] == []
    assert plan["target_range"] == ""
    assert plan["expected_row_count"] == 0
    assert plan["counts"]["already_present"] == 1


def test_duplicate_sheet_id_is_held_and_never_deduplicated(tmp_path):
    source = [("SRC_A_000001", "Alpha", "Artist One"), ("SRC_B_000002", "Bravo", "Artist Two")]
    config, db, sheets = _setup(
        tmp_path,
        source=source,
        sheet_rows=[_row("Alpha", "Artist One", "SRC_A_000001"), _row("Alpha again", "Artist One", "SRC_A_000001")],
    )
    before = copy.deepcopy(sheets.rows)
    plan = build_row_recovery_plan(config, db, sheets, scope="all")

    assert plan["holds"][0]["file_id"] == "SRC_A_000001"
    assert plan["holds"][0]["reason"] == "sheet_duplicate_id"
    assert _ids(plan["items"]) == {"SRC_B_000002"}
    assert sheets.rows == before
    assert sheets.write_count == 0


def test_header_drift_refuses_the_whole_preview(tmp_path):
    source = [("SRC_A_000001", "Alpha", "Artist One")]
    headers = _headers()
    headers[16] = "Wrong Review Header"
    config, db, sheets = _setup(tmp_path, source=source, headers=headers, sheet_rows=[])
    plan = build_row_recovery_plan(config, db, sheets, scope="all")

    assert plan["status"] == "refused"
    assert plan["refused_reason"] == "sheet_schema_invalid"
    assert plan["items"] == []
    assert plan["expected_row_count"] == 0


def test_missing_identity_columns_refuses_rather_than_guessing(tmp_path):
    source = [("SRC_A_000001", "Alpha", "Artist One")]
    headers = _headers()
    headers[0] = ""
    config, db, sheets = _setup(tmp_path, source=source, headers=headers, sheet_rows=[])
    plan = build_row_recovery_plan(config, db, sheets, scope="all")
    assert plan["status"] == "refused"
    assert plan["refused_reason"] == "sheet_identity_columns_missing"


def test_blank_id_rows_are_preserved_and_new_rows_append_after_them(tmp_path):
    source = [("SRC_A_000001", "Alpha", "Artist One")]
    blank = _row("Manual row without ID", "Unknown", "")
    config, db, sheets = _setup(
        tmp_path, source=source, sheet_rows=[blank, _row("Other", "Artist", "OTHER_ID_123")]
    )
    before = copy.deepcopy(sheets.rows)
    plan = build_row_recovery_plan(config, db, sheets, scope="all")

    assert plan["items"][0]["target_row"] == 4
    assert plan["sheet"]["missing_id_rows"] == 1
    assert sheets.rows == before


def test_quarantined_stale_and_ambiguous_records_are_held(tmp_path):
    source = [
        ("SRC_Q_000006", "Quebec", "Artist Q"),
        ("SRC_S_000007", "Sierra", "Artist S"),
        ("SRC_M_000008", "Mike", "Artist M"),
    ]
    config, db, sheets = _setup(
        tmp_path,
        source=source,
        sheet_rows=[_row("Present", "Artist", "PRESENT_ID_01")],
    )
    with closing(db._get_connection()) as conn, conn:
        conn.execute("UPDATE tracks SET quarantined = 1 WHERE file_id = 'SRC_Q_000006'")
        conn.execute("UPDATE tracks SET content_stale = 1 WHERE file_id = 'SRC_S_000007'")
        conn.execute(
            "UPDATE root_membership SET ambiguous = 1 WHERE file_id = 'SRC_M_000008' AND role = 'source'"
        )
    plan = build_row_recovery_plan(config, db, sheets, scope="all")
    reasons = {h["file_id"]: h["reason"] for h in plan["holds"]}
    assert reasons == {
        "SRC_Q_000006": "quarantined",
        "SRC_S_000007": "content_stale",
        "SRC_M_000008": "ambiguous_membership",
    }
    assert plan["items"] == []


def test_incomplete_identity_and_unknown_inventory_ids_are_held(tmp_path):
    source = [("SRC_A_000001", "Alpha", "Artist One")]
    config, db, sheets = _setup(tmp_path, source=source, sheet_rows=[])
    with closing(db._get_connection()) as conn, conn:
        conn.execute("UPDATE tracks SET artist = '' WHERE file_id = 'SRC_A_000001'")

    plan = build_row_recovery_plan(config, db, sheets, scope="all")
    assert plan["holds"][0]["reason"] == "identity_incomplete"

    unknown = build_row_recovery_plan(config, db, sheets, scope="all", file_ids=["NOT_IN_DB_0001"])
    assert unknown["holds"][0]["reason"] == "not_in_inventory"
    assert unknown["items"] == []


def test_manual_conflict_is_held(tmp_path):
    source = [("SRC_A_000001", "Alpha", "Artist One")]
    config, db, sheets = _setup(tmp_path, source=source, sheet_rows=[])
    snapshot = {
        "digest": "d1",
        "files": {
            "SRC_A_000001": {
                "file_id": "SRC_A_000001",
                "status": "held",
                "reason": "manual_row_duplicate",
                "detail": "the ID appears twice",
            }
        },
    }
    plan = build_row_recovery_plan(config, db, sheets, scope="all", manual_snapshot=snapshot)
    assert plan["holds"][0]["reason"] == "manual_conflict"
    assert plan["items"] == []


def test_batch_limit_is_bounded_and_reports_the_remainder(tmp_path):
    source = [(f"SRC_TRK_{n:02d}", f"Title {n}", f"Artist {n}") for n in range(30)]
    config, db, sheets = _setup(tmp_path, source=source, sheet_rows=[])
    plan = build_row_recovery_plan(config, db, sheets, scope="all", max_items=25)
    assert len(plan["items"]) == 25
    assert plan["counts"]["holds_by_reason"]["batch_limit"] == 5
    assert len({i["target_row"] for i in plan["items"]}) == 25


def test_max_items_above_the_hard_cap_is_refused(tmp_path):
    config, db, sheets = _setup(tmp_path, source=[("SRC_A_000001", "Alpha", "Artist One")], sheet_rows=[])
    with pytest.raises(ValueError):
        build_row_recovery_plan(config, db, sheets, max_items=ROW_RECOVERY_HARD_CAP_ITEMS + 1)


def test_grid_limit_holds_rows_instead_of_expanding(tmp_path):
    source = [(f"SRC_TRK_{n:02d}", f"Title {n}", f"Artist {n}") for n in range(5)]
    config, db, sheets = _setup(tmp_path, source=source, sheet_rows=[], row_count=3)
    plan = build_row_recovery_plan(config, db, sheets, scope="all")
    assert len(plan["items"]) == 2
    assert plan["counts"]["holds_by_reason"]["grid_limit_exceeded"] == 3


def test_read_failure_is_a_refusal_not_an_empty_success(tmp_path):
    config, db, sheets = _setup(
        tmp_path, source=[("SRC_A_000001", "Alpha", "Artist One")], sheet_rows=[], fail_read=True
    )
    plan = build_row_recovery_plan(config, db, sheets, scope="all")
    assert plan["status"] == "refused"
    assert plan["refused_reason"] == "sheet_read_failed"
    assert plan["items"] == []
    assert sheets.write_count == 0


def test_digest_binds_payload_and_ignores_timestamps(tmp_path):
    config, db, sheets = _setup(
        tmp_path, source=[("SRC_A_000001", "Alpha", "Artist One")], sheet_rows=[]
    )
    plan = build_row_recovery_plan(config, db, sheets, scope="all")
    digest = compute_row_recovery_sha256(plan)
    assert digest == plan["plan_sha256"]

    retimed = copy.deepcopy(plan)
    retimed["created_utc"] = "2000-01-01T00:00:00+00:00"
    assert compute_row_recovery_sha256(retimed) == digest

    tampered = copy.deepcopy(plan)
    tampered["items"][0]["row_values"][0] = "Replaced"
    assert compute_row_recovery_sha256(tampered) != digest

    widened = copy.deepcopy(plan)
    widened["items"].extend(copy.deepcopy(widened["items"]))
    assert compute_row_recovery_sha256(widened) != digest


def _plan(config, db, sheets, **kwargs):
    return build_row_recovery_plan(config, db, sheets, **kwargs)


def _execute(config, db, sheets, plan, *, ids=None, digest=None, journal=None, **kwargs):
    return execute_row_recovery_plan(
        config,
        db,
        sheets,
        plan,
        digest if digest is not None else plan["plan_sha256"],
        approve_file_ids=list(ids if ids is not None else _ids(plan["items"])),
        journal_path=str(journal or (config.config_dir / "row_recovery.json")),
        **kwargs,
    )


def test_apply_requires_the_exact_digest_and_full_approval(tmp_path):
    config, db, sheets = _setup(
        tmp_path,
        source=[("SRC_A_000001", "Alpha", "Artist One"), ("SRC_B_000002", "Bravo", "Artist Two")],
        sheet_rows=[],
    )
    plan = _plan(config, db, sheets, scope="all")

    with pytest.raises(RuntimeError, match="confirm-sha256"):
        _execute(config, db, sheets, plan, digest="0" * 64)
    with pytest.raises(RuntimeError, match="approvals must name exactly"):
        _execute(config, db, sheets, plan, ids=["SRC_A_000001"])
    with pytest.raises(RuntimeError, match="approvals must name exactly"):
        _execute(config, db, sheets, plan, ids=["SRC_A_000001", "SRC_B_000002", "SRC_EXTRA"])
    assert sheets.write_count == 0

    tampered = copy.deepcopy(plan)
    tampered["items"][0]["target_row"] = 99
    with pytest.raises(RuntimeError, match="confirm-sha256"):
        _execute(config, db, sheets, tampered)
    assert sheets.write_count == 0


def test_dry_run_and_missing_journal_are_refused(tmp_path):
    config, db, sheets = _setup(
        tmp_path, source=[("SRC_A_000001", "Alpha", "Artist One")], sheet_rows=[]
    )
    plan = _plan(config, db, sheets, scope="all")

    config.set("DRY_RUN", "True")
    with pytest.raises(RuntimeError, match="DRY_RUN"):
        _execute(config, db, sheets, plan)
    config.set("DRY_RUN", "False")

    with pytest.raises(RuntimeError, match="journal"):
        execute_row_recovery_plan(
            config,
            db,
            sheets,
            plan,
            plan["plan_sha256"],
            approve_file_ids=_ids(plan["items"]),
            journal_path=None,
        )
    assert sheets.write_count == 0


def test_apply_appends_one_bounded_write_and_verifies_every_row(tmp_path):
    source = [("SRC_A_000001", "Alpha", "Artist One"), ("SRC_B_000002", "Bravo", "Artist Two")]
    config, db, sheets = _setup(tmp_path, source=source, sheet_rows=[])
    plan = _plan(config, db, sheets, scope="all")
    result = _execute(config, db, sheets, plan)

    assert result["status"] == "applied"
    assert result["counts"]["appended"] == 2
    assert sheets.write_count == 1
    assert result["verification"]["status"] == "verified"
    assert result["verification"]["retried"] is False
    assert result["verification"]["prior_rows_missing"] == []

    manifest = db.get_rollback_manifest(result["manifest_id"])
    assert manifest["status"] == "applied"
    assert manifest["kind"] == "sheet_row_recovery"
    assert manifest["intended_rows"] == 2
    journal_file = json.loads((config.config_dir / "row_recovery.json").read_text())
    assert journal_file["plan_sha256"] == plan["plan_sha256"]

    # A repeat preview after success is a no-op: nothing is proposed twice.
    again = _plan(config, db, sheets, scope="all")
    assert again["status"] == "noop"
    assert again["items"] == []


def test_apply_preserves_existing_rows_headers_and_manual_cells(tmp_path):
    source = [("SRC_A_000001", "Alpha", "Artist One"), ("SRC_B_000002", "Bravo", "Artist Two")]
    existing = _row("Existing", "Kept", "EXISTING_ID_1")
    existing[27] = "Hardstyle"
    existing[31] = "Rawstyle"
    headers = _headers()
    config, db, sheets = _setup(tmp_path, source=source, sheet_rows=[existing], headers=headers)
    before_header = copy.deepcopy(sheets.headers)
    before_row = copy.deepcopy(sheets.rows[0])

    plan = _plan(config, db, sheets, scope="all")
    result = _execute(config, db, sheets, plan)

    assert result["status"] == "applied"
    assert sheets.headers == before_header
    assert sheets.rows[0] == before_row
    assert sheets.rows[0][27] == "Hardstyle"
    assert sheets.rows[0][31] == "Rawstyle"


def test_stale_sheet_between_preview_and_apply_fails_closed(tmp_path):
    source = [("SRC_A_000001", "Alpha", "Artist One")]
    config, db, sheets = _setup(tmp_path, source=source, sheet_rows=[])
    plan = _plan(config, db, sheets, scope="all")

    sheets.rows.append(_row("Concurrent", "Editor", "CONCURRENT_00"))
    result = _execute(config, db, sheets, plan)

    assert result["status"] == "stale_plan"
    assert sheets.write_count == 0
    assert result["counts"]["appended"] == 0
    assert all(row["state"] == "stale_plan" for row in result["rows"])


def test_id_appearing_after_preview_is_held_and_not_duplicated(tmp_path):
    source = [("SRC_A_000001", "Alpha", "Artist One"), ("SRC_B_000002", "Bravo", "Artist Two")]
    config, db, sheets = _setup(tmp_path, source=source, sheet_rows=[])
    plan = _plan(config, db, sheets, scope="all")

    # Another writer adds exactly one of the approved IDs before apply. The appearing ID is held
    # and the remaining planned row is stale: the whole plan is invalidated, never extended.
    sheets.rows.append(_row("Bravo", "Artist Two", "SRC_B_000002"))
    result = _execute(config, db, sheets, plan)

    states = {row["file_id"]: row["state"] for row in result["rows"]}
    assert states["SRC_B_000002"] == "held_recheck"
    assert states["SRC_A_000001"] == "stale_plan"
    assert result["status"] == "stale_plan"
    assert result["counts"]["held_recheck"] == 1
    assert result["counts"]["appended"] == 0
    assert sheets.write_count == 0
    occurrences = [
        row for row in sheets.rows if len(row) > 14 and str(row[14]).strip() == "SRC_B_000002"
    ]
    assert len(occurrences) == 1


def test_all_ids_appearing_after_preview_is_a_noop(tmp_path):
    source = [("SRC_A_000001", "Alpha", "Artist One")]
    config, db, sheets = _setup(tmp_path, source=source, sheet_rows=[])
    plan = _plan(config, db, sheets, scope="all")

    sheets.rows.append(_row("Alpha", "Artist One", "SRC_A_000001"))
    result = _execute(config, db, sheets, plan)

    assert result["status"] == "noop_already_present"
    assert sheets.write_count == 0


def test_timeout_after_commit_is_reconciled_without_retry(tmp_path):
    source = [("SRC_A_000001", "Alpha", "Artist One")]
    config, db, sheets = _setup(tmp_path, source=source, sheet_rows=[])
    plan = _plan(config, db, sheets, scope="all")

    sheets.fail_write_after_commit = True
    result = _execute(config, db, sheets, plan)

    assert result["status"] == "applied"
    assert result["counts"]["appended"] == 1
    assert sheets.write_count == 1
    assert result["verification"]["write_error"]
    assert result["verification"]["retried"] is False


def test_rejected_write_is_reported_and_not_retried(tmp_path):
    source = [("SRC_A_000001", "Alpha", "Artist One")]
    config, db, sheets = _setup(tmp_path, source=source, sheet_rows=[])
    plan = _plan(config, db, sheets, scope="all")

    sheets.fail_write = FakeHttpError(400, "invalid range")
    result = _execute(config, db, sheets, plan)

    assert result["status"] == "failed"
    assert sheets.write_count == 1
    assert result["counts"]["appended"] == 0
    assert result["verification"]["retried"] is False
    manifest = db.get_rollback_manifest(result["manifest_id"])
    assert manifest["status"] == "failed"


def test_unverifiable_write_is_unknown_and_not_retried(tmp_path):
    source = [("SRC_A_000001", "Alpha", "Artist One")]
    config, db, sheets = _setup(tmp_path, source=source, sheet_rows=[])
    plan = _plan(config, db, sheets, scope="all")

    # The write applies nothing, then the transport fails ambiguously.
    sheets.write_values_raw = lambda *_a, **_k: (_ for _ in ()).throw(TimeoutError("timed out"))
    result = _execute(config, db, sheets, plan)

    assert result["status"] == "unknown_needs_reconcile"
    assert result["counts"]["appended"] == 0
    assert result["verification"]["write_requests"] == 1


def test_apply_refuses_when_the_grid_is_unknown(tmp_path):
    source = [("SRC_A_000001", "Alpha", "Artist One")]
    config, db, sheets = _setup(
        tmp_path,
        source=source,
        sheet_rows=[],
        metadata_failure=FakeHttpError(503, "metadata unavailable"),
    )
    plan = _plan(config, db, sheets, scope="all")
    assert plan["preconditions"]["grid_checked"] is False

    result = _execute(config, db, sheets, plan)
    assert result["status"] == "held_recheck"
    assert sheets.write_count == 0


def test_manual_digest_change_between_preview_and_apply_is_stale(tmp_path):
    source = [("SRC_A_000001", "Alpha", "Artist One")]
    config, db, sheets = _setup(tmp_path, source=source, sheet_rows=[])
    snapshot = {"digest": "manual-d1", "files": {"SRC_A_000001": {"file_id": "SRC_A_000001", "status": "locks_only"}}}
    plan = _plan(config, db, sheets, scope="all", manual_snapshot=snapshot)
    assert plan["items"]

    changed = {"digest": "manual-d2", "files": {"SRC_A_000001": {"file_id": "SRC_A_000001", "status": "locks_only"}}}
    result = _execute(config, db, sheets, plan, manual_snapshot=changed)
    assert result["status"] == "stale_plan"
    assert sheets.write_count == 0


def test_validation_coverage_is_reported_and_never_installed(tmp_path):
    source = [("SRC_A_000001", "Alpha", "Artist One")]
    config, db, sheets = _setup(
        tmp_path, source=source, sheet_rows=[], validation_covered=False
    )
    plan = _plan(config, db, sheets, scope="all")
    result = _execute(config, db, sheets, plan)

    coverage = result["validation_coverage"]
    assert coverage["checked"] is True
    assert coverage["covered"] is False
    assert set(coverage["columns"]) == {"User Genre", "User Subgenre"}
    assert sheets.batch_updates == []
    assert sheets.write_count == 1


def test_plan_is_read_only_and_digest_stable_between_identical_previews(tmp_path):
    source = [("SRC_A_000001", "Alpha", "Artist One"), ("SRC_B_000002", "Bravo", "Artist Two")]
    config, db, sheets = _setup(tmp_path, source=source, sheet_rows=[])
    first = _plan(config, db, sheets, scope="all")
    second = _plan(config, db, sheets, scope="all")

    assert sheets.write_count == 0
    assert first["plan_sha256"] == second["plan_sha256"]
    assert first["safety"]["conditional_insert"] is False
    assert first["safety"]["additive_only"] is True
    assert first["safety"]["drive_operations"] is False
    assert any("no cross-writer lock" in note for note in first["limitations"])
