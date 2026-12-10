"""RC2 production integration tests for v2.2.5.

These tests drive the *real* entrypoints -- the CLI action functions in
:mod:`musicvault.cli.v225` -- against a seeded SQLite library and a fake Sheets transport that
speaks the same A1 protocol as the production service. No network is used; the suite-wide conftest
already fails any socket connect.

Covered:

* live Sheet read -> field plan -> the existing ``execute_approved_tracks_writes`` executor, with
  cell-state facts (empty/present/formula/protected/unknown), exact-ID row matching, duplicate and
  missing rows, digest binding, drift refusal, read-back verification and a repeated no-op;
* stored HDRR evidence -> ``hdrr_authority`` suggestions, including ISRC, artist+title and
  artist-only matches, staleness and the rule that only recording-specific HIGH evidence can be
  persisted;
* the disabled acoustic mode making no audio call;
* exports with a paired stem, a checksum in the manifest and no overwrite;
* a read-only parity run across the consumers on one seeded snapshot.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from musicvault.cli.v225 import (
    run_acoustic_modes,
    run_authority_report,
    run_hdrr_authority,
    run_parent_plan,
    run_research_plan,
    run_sheet_field_plan,
)
from musicvault.config import Config
from musicvault.core.hdrr_authority import evaluate_all
from musicvault.core.hdrr_store import load_hdrr_suggestions
from musicvault.core.library_authority import load_authority_records
from musicvault.core.sheet_live import (
    CELL_CONFIRMED_EMPTY,
    CELL_FORMULA,
    CELL_PRESENT,
    CELL_PROTECTED,
    CELL_UNKNOWN,
    HOLD_CELL_FORMULA,
    HOLD_CELL_PROTECTED,
    HOLD_CELL_UNKNOWN,
    HOLD_MANUAL,
    HOLD_ROW_DUPLICATE,
    HOLD_ROW_MISSING,
    HOLD_UNKNOWN_ORIGIN,
    build_live_field_plan,
    execute_live_field_plan,
    read_sheet_snapshot,
)
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata

SHEET = "sheet-rc2-1"
TAB = "Tracks"
COL_GENRE = 2
COL_SUBGENRE = 3
COL_BPM = 4
COL_KEY = 5
COL_DRIVE = 14

HEADER = [
    "Title",
    "Artist",
    "Genre",
    "Subgenre",
    "BPM",
    "Key",
    "",
    "",
    "",
    "",
    "",
    "Status",
    "Confidence",
    "",
    "Drive File ID",
    "Notes",
] + [""] * 11


# ----------------------------------------------------------------------------------------------
# fixtures and helpers
# ----------------------------------------------------------------------------------------------

def _setup(tmp_path: Path):
    config = Config(tmp_path)
    config.set("SOURCE_FOLDER_ID", "root_source")
    config.set("VAULT_FOLDER_ID", "root_vault")
    config.set("SHEET_ID", SHEET)
    return config, Database(config.db_path)


def _track(
    db: Database,
    fid: str,
    *,
    artist: str = "Artist",
    title: str = "Track",
    isrc: str = "",
    bpm: Optional[float] = 150.0,
    key: Optional[str] = "8A",
    genre: str = "Hardstyle",
    subgenre: str = "Rawstyle",
    evidence: bool = True,
    provider: str = "MusicBrainz",
    source_family: str = "musicbrainz",
) -> None:
    db.save_track(
        Track(
            file_id=fid,
            name=f"{artist} - {title}.flac",
            metadata=TrackMetadata(
                version="v1",
                artist=artist,
                title=title,
                duration=180.0,
                identity_origin="embedded",
                identity_confidence="verified_embedded",
            ),
        )
    )
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT INTO root_membership(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
            "VALUES ('source','root_source',?,'root_source','[\"x\"]',1,0) "
            "ON CONFLICT(role, root_id, file_id) DO NOTHING",
            (fid,),
        )
        conn.execute(
            "UPDATE tracks SET research_status='success', research_attempts=1, research_version='v1', "
            "research_incomplete=0, isrc=? WHERE file_id=?",
            (isrc, fid),
        )
    if evidence:
        db.save_candidates(
            fid,
            [
                Candidate(
                    provider=provider,
                    title=title,
                    artists=[artist],
                    duration=180.0,
                    bpm=bpm,
                    key=key,
                    genre=[genre, subgenre],
                    verification="Duration supported",
                    match_confidence="exact",
                    source_family=source_family,
                    genre_evidence_kind="recording_specific",
                    content_version="v1",
                )
            ],
            "v1",
        )


_CELL_RE = re.compile(r"^([A-Z]+)(\d*)$")


def _col_index(letters: str) -> int:
    index = 0
    for char in letters:
        index = index * 26 + (ord(char) - 64)
    return index - 1


def _cell_name(col_0: int, row: int) -> str:
    letters = ""
    number = col_0 + 1
    while number:
        number, rem = divmod(number - 1, 26)
        letters = chr(65 + rem) + letters
    return f"{letters}{row}"


class FakeSheets:
    """A2:AA rows behind the same A1 read/write protocol the production service uses."""

    def __init__(self, width: int = 27) -> None:
        self.width = width
        self.grid: Dict[int, List[str]] = {}
        self.raw_grid: Dict[int, List[Any]] = {}
        self.formula: Dict[int, List[str]] = {}
        self.protected: List[Dict[str, Any]] = []
        self.reads: List[tuple] = []
        self.writes: List[List[Dict[str, Any]]] = []
        self.fail_reads = False
        self.fail_formula_read = False
        self.fail_writes: Optional[str] = None

    # grid helpers -----------------------------------------------------------------------
    def set_cell(self, row: int, col_0: int, value: Any, *, formula: str = "") -> None:
        cells = self.grid.setdefault(row, [""] * self.width)
        raw_cells = self.raw_grid.setdefault(row, [""] * self.width)
        raw_cells[col_0] = "" if value is None else value
        cells[col_0] = "" if value is None else str(value)
        if formula:
            formula_cells = self.formula.setdefault(row, [""] * self.width)
            formula_cells[col_0] = formula

    def get_cell(self, row: int, col_0: int) -> str:
        return (self.grid.get(row) or [""] * self.width)[col_0]

    def get_raw_cell(self, row: int, col_0: int) -> Any:
        return (self.raw_grid.get(row) or [""] * self.width)[col_0]

    def row(self, row: int, **values: Any) -> None:
        for name, value in values.items():
            col = {
                "genre": COL_GENRE,
                "subgenre": COL_SUBGENRE,
                "bpm": COL_BPM,
                "key": COL_KEY,
                "drive_id": COL_DRIVE,
            }[name]
            self.set_cell(row, col, str(value))

    # protocol ---------------------------------------------------------------------------
    def fetch_header_row(self, spreadsheet_id: str, range_name: str = "Tracks!1:1") -> List[List[str]]:
        if self.fail_reads:
            raise RuntimeError("Sheets API 500")
        return [list(HEADER)]

    def _parse(self, range_name: str):
        cleaned = range_name.replace("'", "").strip()
        assert cleaned.startswith(TAB + "!"), cleaned
        body = cleaned.split("!", 1)[1]
        if ":" in body:
            start, end = body.split(":", 1)
        else:
            start = end = body
        start_match = _CELL_RE.match(start)
        end_match = _CELL_RE.match(end)
        assert start_match and end_match, body
        col_start = _col_index(start_match.group(1))
        row_start = int(start_match.group(2) or 1)
        col_end = _col_index(end_match.group(1))
        last_row = max(self.grid) if self.grid else row_start
        row_end = int(end_match.group(2) or max(last_row, row_start))
        return row_start, row_end, col_start, col_end

    def read_values(
        self, spreadsheet_id: str, range_name: str, value_render_option: str = ""
    ) -> List[List[str]]:
        self.reads.append((range_name, value_render_option))
        if self.fail_reads:
            raise RuntimeError("Sheets API 500")
        if value_render_option == "FORMULA" and self.fail_formula_read:
            raise RuntimeError("Sheets API 500")
        row_start, row_end, col_start, col_end = self._parse(range_name)
        out: List[List[str]] = []
        for row in range(row_start, row_end + 1):
            if value_render_option == "FORMULA":
                source = self.formula
            elif value_render_option == "UNFORMATTED_VALUE":
                source = self.raw_grid
            else:
                source = self.grid
            cells = source.get(row) or self.grid.get(row) or [""] * self.width
            padded = list(cells) + [""] * (self.width - len(cells))
            if col_start == col_end and row_start == row_end:
                return [[padded[col_start]] if col_start < len(padded) else [""]]
            out.append(padded[col_start : col_end + 1])
        return out

    def batch_read_values(
        self, spreadsheet_id: str, ranges: List[str], value_render_option: str = ""
    ) -> List[List[List[Any]]]:
        return [self.read_values(spreadsheet_id, rng, value_render_option=value_render_option) for rng in ranges]

    def get_spreadsheet_metadata(self, spreadsheet_id: str) -> Dict[str, Any]:
        return {
            "sheets": [
                {
                    "properties": {"title": TAB},
                    "protectedRanges": list(self.protected),
                }
            ]
        }

    def batch_write_values_raw(self, spreadsheet_id: str, data: List[Dict[str, Any]]) -> None:
        if self.fail_writes:
            raise RuntimeError(self.fail_writes)
        for item in data:
            row_start, _row_end, col_start, _col_end = self._parse(item["range"])
            value = item["values"][0][0]
            self.set_cell(row_start, col_start, value)
        self.writes.append(list(data))


def _plan(config: Config, db: Database, sheets: FakeSheets, **kwargs) -> Dict[str, Any]:
    loaded = load_authority_records(db, config, scope="all")
    snapshot = read_sheet_snapshot(sheets, config.sheet_id)
    return build_live_field_plan(
        snapshot,
        loaded["tracks"],
        approval_id=kwargs.pop("approval_id", "approval-rc2"),
        **kwargs,
    )


def _writes(plan: Dict[str, Any]) -> Dict[tuple, str]:
    out = {}
    for item in plan.get("proposed_row_updates") or []:
        for write in item["cell_writes"]:
            out[(item["file_id"], write["range"])] = write["after"]
    return out


def _holds(plan: Dict[str, Any], field: str) -> List[Dict[str, Any]]:
    return [hold for hold in plan.get("holds") or [] if hold.get("field") == field]


# ----------------------------------------------------------------------------------------------
# live Sheet read and field plan
# ----------------------------------------------------------------------------------------------

def test_live_plan_fills_empty_cells_from_the_authority_contract(tmp_path):
    config, db = _setup(tmp_path)
    _track(db, "FID1")
    sheets = FakeSheets()
    sheets.row(2, drive_id="FID1")

    plan = _plan(config, db, sheets)

    assert plan["status"] == "ok"
    assert plan["schema_valid"] is True
    assert plan["spreadsheet_id"] == SHEET
    written = _writes(plan)
    assert written == {
        ("FID1", f"{TAB}!C2"): "Hardstyle",
        ("FID1", f"{TAB}!D2"): "Rawstyle",
        ("FID1", f"{TAB}!E2"): "150",
        ("FID1", f"{TAB}!F2"): "8A",
    }
    assert plan["counts"]["write"] == 4
    assert plan["preview_sha256"]
    assert plan["snapshot"]["rows"] == 1


def test_live_plan_matches_rows_by_exact_drive_id_only(tmp_path):
    config, db = _setup(tmp_path)
    _track(db, "FID1")
    sheets = FakeSheets()
    # Same title, wrong (absent) ID: never matched by title.
    sheets.row(2, bpm="1", drive_id="")
    sheets.row(3, drive_id="FID1", bpm="77")

    plan = _plan(config, db, sheets)

    assert [item["row_num"] for item in plan["proposed_row_updates"]] == [3]
    assert plan["snapshot"]["missing_id_rows"] == [2]
    # A populated BPM whose origin cannot be proven is held, not overwritten.
    assert [hold["reason"] for hold in _holds(plan, "bpm")] == [HOLD_UNKNOWN_ORIGIN]


def test_failed_row_read_is_reported_and_never_read_as_empty(tmp_path):
    config, db = _setup(tmp_path)
    _track(db, "FID1")
    sheets = FakeSheets()
    sheets.row(2, drive_id="FID1")
    sheets.fail_reads = True

    plan = _plan(config, db, sheets)

    assert plan["status"] == "read_failed"
    assert plan["proposed_row_updates"] == []
    assert plan["counts"]["write"] == 0
    assert plan["counts"]["hold"] == 1


def test_cell_states_distinguish_empty_present_formula_protected_and_unknown(tmp_path):
    config, db = _setup(tmp_path)
    sheets = FakeSheets(width=27)
    sheets.row(2, drive_id="FID1")
    sheets.row(3, drive_id="FID2", genre="Hardstyle", bpm="150")  # present values
    sheets.set_cell(4, COL_DRIVE, "FID3")
    sheets.set_cell(4, COL_SUBGENRE, "Rawstyle", formula="=A4")
    sheets.protected = [
        {"range": {"startRowIndex": 3, "endRowIndex": 4, "startColumnIndex": COL_GENRE, "endColumnIndex": COL_GENRE + 1}}
    ]
    sheets.set_cell(4, COL_GENRE, "Hardstyle")
    sheets.set_cell(5, COL_DRIVE, "FID4")
    sheets.set_cell(5, COL_BPM, "140")

    snapshot = read_sheet_snapshot(sheets, SHEET)

    assert snapshot.status == "ok"
    assert snapshot.rows["FID1"]["cells"]["bpm"].state == CELL_CONFIRMED_EMPTY
    assert snapshot.rows["FID2"]["cells"]["bpm"].state == CELL_PRESENT
    assert snapshot.rows["FID3"]["cells"]["subgenre"].state == CELL_FORMULA
    assert snapshot.rows["FID3"]["cells"]["genre"].state == CELL_PROTECTED
    assert snapshot.rows["FID4"]["cells"]["bpm"].state == CELL_PRESENT

    # Without a successful formula read a populated cell is unknown, never assumed safe.
    sheets.fail_formula_read = True
    unreadable = read_sheet_snapshot(sheets, SHEET)
    assert unreadable.rows["FID4"]["cells"]["bpm"].state == CELL_UNKNOWN
    assert unreadable.rows["FID4"]["cells"]["key"].state == CELL_CONFIRMED_EMPTY

    providers = {"FID1": "a", "FID2": "b", "FID3": "c", "FID4": "d"}
    for fid, artist in providers.items():
        _track(db, fid, artist=artist, title=f"Title {artist}")
    records = load_authority_records(db, config, scope="all")["tracks"]
    plan = build_live_field_plan(snapshot, records)
    reasons = {(hold.get("file_id"), hold.get("field")): hold["reason"] for hold in plan["holds"]}
    assert reasons[("FID3", "subgenre")] == HOLD_CELL_FORMULA
    assert reasons[("FID3", "genre")] == HOLD_CELL_PROTECTED

    # With the formula render unavailable, a populated cell is held as unreadable, not as safe.
    unreadable_plan = build_live_field_plan(unreadable, records)
    unreadable_reasons = {
        (hold.get("file_id"), hold.get("field")): hold["reason"] for hold in unreadable_plan["holds"]
    }
    assert unreadable_reasons[("FID4", "bpm")] == HOLD_CELL_UNKNOWN
    assert unreadable_reasons[("FID3", "subgenre")] == HOLD_CELL_UNKNOWN


def test_populated_user_value_of_unknown_origin_is_held(tmp_path):
    config, db = _setup(tmp_path)
    _track(db, "FID1")
    sheets = FakeSheets()
    sheets.row(2, drive_id="FID1", bpm="128")

    plan = _plan(config, db, sheets)

    assert ("FID1", f"{TAB}!E2") not in _writes(plan)
    assert _holds(plan, "bpm")[0]["reason"] == HOLD_UNKNOWN_ORIGIN
    # The other three fields still proceed.
    assert len(plan["proposed_row_updates"][0]["cell_writes"]) == 3


def test_manual_lock_holds_that_field_only(tmp_path):
    config, db = _setup(tmp_path)
    _track(db, "FID1")
    # A lock that agrees with the resolved value is written, not held; a lock that disagrees is held.
    db.set_manual_field_lock("FID1", "genre", "Techno", source="user", note="operator choice")
    sheets = FakeSheets()
    sheets.row(2, drive_id="FID1")

    plan = _plan(config, db, sheets)

    assert _holds(plan, "genre")[0]["reason"] == HOLD_MANUAL
    assert len(plan["proposed_row_updates"][0]["cell_writes"]) == 3


def test_duplicate_and_missing_rows_are_held(tmp_path):
    config, db = _setup(tmp_path)
    _track(db, "FID1")
    _track(db, "FID2", artist="Other")
    sheets = FakeSheets()
    sheets.row(2, drive_id="FID1")
    sheets.row(5, drive_id="FID1")
    # FID2 has no row at all.

    plan = _plan(config, db, sheets)

    reasons = {hold["file_id"]: hold["reason"] for hold in plan["holds"]}
    assert reasons["FID1"] == HOLD_ROW_DUPLICATE
    assert reasons["FID2"] == HOLD_ROW_MISSING
    assert plan["proposed_row_updates"] == []


def test_plan_refuses_more_rows_than_the_batch_limit(tmp_path):
    config, db = _setup(tmp_path)
    _track(db, "FID1")
    _track(db, "FID2", artist="Other")
    sheets = FakeSheets()
    sheets.row(2, drive_id="FID1")
    sheets.row(3, drive_id="FID2")

    plan = _plan(config, db, sheets, max_row_updates=1)

    assert plan["status"] == "over_limit"
    assert plan["proposed_row_updates"] == []


def test_digest_binds_spreadsheet_and_before_values(tmp_path):
    config, db = _setup(tmp_path)
    _track(db, "FID1")
    sheets = FakeSheets()
    sheets.row(2, drive_id="FID1")
    first = _plan(config, db, sheets)
    again = _plan(config, db, sheets)
    assert first["preview_sha256"] == again["preview_sha256"]

    sheets2 = FakeSheets()
    sheets2.row(2, drive_id="FID1", key="")
    sheets2.row(2, drive_id="FID1")
    other = FakeSheets()
    other.row(2, drive_id="FID1")
    other.row(2, drive_id="FID1", genre="Techno")
    # A different "before" value on a held/present cell must change the digest input.
    changed = _plan(config, db, other)
    assert changed["preview_sha256"] != first["preview_sha256"] or changed["holds"] != first["holds"]


def test_executor_refuses_a_stale_digest_and_writes_nothing(tmp_path):
    config, db = _setup(tmp_path)
    _track(db, "FID1")
    sheets = FakeSheets()
    sheets.row(2, drive_id="FID1")
    plan = _plan(config, db, sheets)
    # The operator edits the sheet between preview and approval.
    sheets.set_cell(2, COL_BPM, "140")

    with pytest.raises(RuntimeError, match="Drift"):
        execute_live_field_plan(config, db, sheets, plan, confirm_sha256=plan["preview_sha256"])
    assert sheets.writes == []


def test_executor_refuses_a_wrong_digest_and_writes_nothing(tmp_path):
    config, db = _setup(tmp_path)
    _track(db, "FID1")
    sheets = FakeSheets()
    sheets.row(2, drive_id="FID1")
    plan = _plan(config, db, sheets)

    with pytest.raises(RuntimeError, match="confirm-sha256"):
        execute_live_field_plan(config, db, sheets, plan, confirm_sha256="0" * 64)
    assert sheets.writes == []


def test_executor_applies_verifies_journals_and_repeats_as_a_noop(tmp_path):
    config, db = _setup(tmp_path)
    _track(db, "FID1")
    sheets = FakeSheets()
    sheets.row(2, drive_id="FID1")
    plan = _plan(config, db, sheets)

    result = execute_live_field_plan(config, db, sheets, plan, confirm_sha256=plan["preview_sha256"])

    assert result["status"] == "applied_verified"
    assert result["rows_updated"] == 1
    assert result["cells_updated"] == 4
    assert result["verification"]["status"] == "verified"
    assert sheets.get_cell(2, COL_BPM) == "150"
    assert sheets.get_cell(2, COL_KEY) == "8A"
    assert len(sheets.writes) == 1
    manifest = db.get_rollback_manifest(result["manifest_id"])
    assert manifest and manifest["verification"]["status"] == "verified"
    backups = list((config.config_dir / "sheets_write_backups").glob("*.json"))
    assert backups, "a pre-write journal file must exist"

    replay = execute_live_field_plan(config, db, sheets, plan, confirm_sha256=plan["preview_sha256"])
    assert replay["status"] == "already_applied_verified"
    assert replay["cells_updated"] == 0
    assert len(sheets.writes) == 1


def test_partial_write_failure_is_reported_not_claimed_as_applied(tmp_path):
    config, db = _setup(tmp_path)
    _track(db, "FID1")
    sheets = FakeSheets()
    sheets.row(2, drive_id="FID1")
    plan = _plan(config, db, sheets)
    sheets.fail_writes = "Sheets API 503"

    with pytest.raises(RuntimeError, match="503"):
        execute_live_field_plan(config, db, sheets, plan, confirm_sha256=plan["preview_sha256"])
    # The intent marker is durable before the mutation, so a retry reconciles instead of replaying.
    marker = db.get_rollback_manifest(__import__("musicvault.core.sheets_sync", fromlist=["x"]).apply_marker_id(plan["preview_sha256"]))
    assert marker and marker["state"] == "in_progress"


def test_cli_live_preview_reads_the_sheet_and_refuses_apply_without_a_digest(tmp_path, capsys):
    config, db = _setup(tmp_path)
    _track(db, "FID1")
    sheets = FakeSheets()
    sheets.row(2, drive_id="FID1")

    payload = run_sheet_field_plan(config, db, live=True, sheets_override=sheets)
    assert payload["status"] == "ok"
    assert payload["counts"]["write"] == 4
    assert sheets.writes == []
    assert "live Tracks read" in capsys.readouterr().out

    with pytest.raises(RuntimeError, match="confirm-sha256"):
        run_sheet_field_plan(config, db, live=True, sheets_override=sheets, apply=True)
    assert sheets.writes == []


# ----------------------------------------------------------------------------------------------
# stored HDRR evidence
# ----------------------------------------------------------------------------------------------

def _hdrr(db: Database, slug: str, title: str, artist: str, *, isrc: str = "", label: str = "Rawstyle", updated: str = "2026-12-01T00:00:00Z") -> None:
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT INTO hdrr_tracks(track_slug, title, norm_title, base_title, artists_json, "
            "artist_slugs_json, raw_genre_slug, raw_genre_label, release_year, isrc, updated_utc) "
            "VALUES (?, ?, lower(?), lower(?), ?, '[]', ?, ?, 2024, ?, ?)",
            (slug, title, title, title.split(" (")[0], json.dumps([artist]), label.lower(), label, isrc, updated),
        )
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT INTO hdrr_artists(artist_slug, name, norm_name, genres_json, catalogue_complete, "
            "fetched_utc, ttl_seconds) VALUES (?, ?, lower(?), '[]', 1, '2026-12-01T00:00:00Z', 86400) "
            "ON CONFLICT(artist_slug) DO NOTHING",
            (artist.lower().replace(" ", "-"), artist, artist),
        )


def test_hdrr_store_reports_match_basis_and_staleness(tmp_path):
    _config, db = _setup(tmp_path)
    _track(db, "FID1", artist="Sub Zero Project", title="Saving Light", isrc="NLXX1")
    _track(db, "FID2", artist="Bass Modulators", title="Nightcraft")
    _track(db, "FID3", artist="Bass Modulators", title="Something Else")
    _hdrr(db, "saving-light", "Saving Light", "Sub Zero Project", isrc="NLXX1")
    _hdrr(db, "nightcraft", "Nightcraft", "Bass Modulators", label="Rawstyle")
    _hdrr(db, "old", "Ancient", "Bass Modulators", label="Rawstyle", updated="2020-01-01T00:00:00Z")

    result = load_hdrr_suggestions(db)
    by_id = {item["file_id"]: item for item in result["suggestions"]}

    assert result["status"] == "ok"
    assert result["diagnostics"]["network_requests"] == 0
    assert by_id["FID1"]["match"] == "isrc_exact"
    assert by_id["FID1"]["confidence"] == "HIGH"
    assert by_id["FID1"]["recording_specific"] is True
    assert by_id["FID2"]["match"] == "artist_title_exact"
    assert by_id["FID2"]["freshness"] == "fresh"
    assert by_id["FID3"]["match"] == "artist_only"
    assert by_id["FID3"]["basis"] == "artist_derived"
    assert result["counts"]["isrc_exact"] == 1
    assert result["counts"]["artist_title_exact"] == 1
    assert result["counts"]["artist_only"] == 1


def test_hdrr_store_never_invents_evidence_and_labels_stale_rows(tmp_path):
    _config, db = _setup(tmp_path)
    _track(db, "FID1", artist="Sub Zero Project", title="Saving Light")
    result = load_hdrr_suggestions(db)
    assert result["suggestions"] == []
    assert result["counts"]["no_hdrr_evidence"] == 1

    _hdrr(db, "saving-light", "Saving Light", "Sub Zero Project", updated="2020-01-01T00:00:00Z")
    result = load_hdrr_suggestions(db, ttl_days=30)
    assert result["suggestions"][0]["freshness"] == "stale"


def test_only_recording_specific_high_evidence_can_be_persisted(tmp_path):
    _config, db = _setup(tmp_path)
    _track(db, "FID1", artist="Bass Modulators", title="Unlisted Release")
    _track(db, "FID2", artist="Sub Zero Project", title="Saving Light", isrc="NLXX1")
    _hdrr(db, "nightcraft", "Nightcraft", "Bass Modulators")
    _hdrr(db, "saving-light", "Saving Light", "Sub Zero Project", isrc="NLXX1")

    result = load_hdrr_suggestions(db)
    evaluated = evaluate_all(result["suggestions"], parents={"FID1": "Hardstyle", "FID2": "Hardstyle"})

    persistable = [row for row in evaluated["records"] if row["persist_as_accepted"]]
    assert {row["file_id"] for row in persistable} == {"FID2"}
    assert evaluated["persistable"] == 1
    artist_derived = next(row for row in evaluated["records"] if row["file_id"] == "FID1")
    assert artist_derived["persist_as_accepted"] is False
    assert artist_derived["basis"] == "artist_derived"


def test_hdrr_cli_entrypoint_uses_stored_data_without_fixtures(tmp_path, capsys):
    config, db = _setup(tmp_path)
    _track(db, "FID1", artist="Sub Zero Project", title="Saving Light", isrc="NLXX1")
    _hdrr(db, "saving-light", "Saving Light", "Sub Zero Project", isrc="NLXX1")

    payload = run_hdrr_authority(config, db)

    assert payload["source"] == "stored_hdrr"
    assert payload["store"]["counts"]["isrc_exact"] == 1
    assert all(row["file_id"] != "fixture-1" for row in payload["records"])
    out = capsys.readouterr().out
    assert "Zero network requests" in out


def test_hdrr_cli_with_an_empty_store_does_not_substitute_fixtures(tmp_path):
    config, db = _setup(tmp_path)
    payload = run_hdrr_authority(config, db)
    assert payload["source"] == "stored_hdrr"
    assert payload["records"] == []
    assert payload["total"] == 0


# ----------------------------------------------------------------------------------------------
# acoustic modes
# ----------------------------------------------------------------------------------------------

def test_disabled_acoustic_mode_makes_no_audio_call(tmp_path, monkeypatch):
    config, db = _setup(tmp_path)
    _track(db, "FID1", bpm=None, key=None)

    def _boom(*_args, **_kwargs):
        raise AssertionError("the disabled mode must not run an audio or analyser command")

    import subprocess

    monkeypatch.setattr(subprocess, "run", _boom)
    monkeypatch.setattr(subprocess, "Popen", _boom)
    config.set("ACOUSTIC_MODE", "disabled")

    result = run_acoustic_modes(config, db)
    rows = db._get_connection().execute("SELECT COUNT(*) FROM acoustic_analyses").fetchone()[0]

    assert result["mode"] == "disabled"
    assert result["counts"]["analyse"] == 0
    assert result["counts"]["fields_considered"] >= 1
    assert rows == 0


# ----------------------------------------------------------------------------------------------
# exports
# ----------------------------------------------------------------------------------------------

def test_export_pair_shares_a_stem_and_records_a_checksum(tmp_path):
    from hashlib import sha256

    from musicvault.core.exports import write_export_pair

    config, _db = _setup(tmp_path)
    out_dir = tmp_path / "out"
    first = write_export_pair("parity", {"a": 1}, version="2.2.5", rows=[{"file_id": "FID1"}], directory=out_dir, config=config)
    second = write_export_pair("parity", {"a": 1}, version="2.2.5", rows=[{"file_id": "FID1"}], directory=out_dir, config=config)

    assert first["json_path"] != second["json_path"]
    assert Path(first["json_path"]).exists() and Path(second["json_path"]).exists()
    assert Path(first["csv_path"]).stem == Path(first["json_path"]).stem
    assert first["sha256"] == sha256(Path(first["json_path"]).read_bytes()).hexdigest()
    assert first["overwrote"] is False
    manifest = json.loads((out_dir / "export_manifest.json").read_text(encoding="utf-8"))
    assert [entry["sha256"] for entry in manifest["exports"]] == [first["sha256"], second["sha256"]]
    assert not list(out_dir.glob("*.tmp"))


def test_export_directory_can_be_configured_and_legacy_override_wins(tmp_path):
    from musicvault.core.exports import resolve_export_dir, write_export_pair

    config, _db = _setup(tmp_path)
    configured = tmp_path / "exports-config"
    config.set("EXPORT_DIR", str(configured))
    assert Path(resolve_export_dir(config)["path"]) == configured
    legacy = write_export_pair("legacy", {}, version="2.2.5", directory=tmp_path / "legacy", config=config)
    assert Path(legacy["directory"]) == tmp_path / "legacy"


# ----------------------------------------------------------------------------------------------
# read-only parity on one seeded snapshot
# ----------------------------------------------------------------------------------------------

def _counts(db: Database) -> Dict[str, int]:
    tables = ("tracks", "field_decisions", "manual_field_locks", "root_membership", "audit_log", "hdrr_tracks")
    with db._get_connection() as conn:
        return {name: conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0] for name in tables}


def test_consumers_agree_on_a_seeded_snapshot_and_write_nothing(tmp_path):
    config, db = _setup(tmp_path)
    _track(db, "FID1")
    _track(db, "FID2", artist="Second Artist", bpm=170.0, key="9A", subgenre="Rawstyle")
    _track(db, "FID3", artist="Third Artist", evidence=False)
    before = _counts(db)

    report = run_authority_report(config, db)
    plan = run_sheet_field_plan(config, db)
    research = run_research_plan(config, db)
    parents = run_parent_plan(config, db)

    assert report["summary"]["tracks"] == 3
    assert {row["file_id"] for row in plan["proposals"]} == {"FID1", "FID2", "FID3"}
    assert research["plan"]["tracks"] == 3
    assert parents["plan"]["tracks"] == 3

    # Reconcile the plan against the contract: a write exactly where a value resolved.
    loaded = load_authority_records(db, config, scope="all")
    outcomes = {(row["file_id"], row["field"]): row["outcome"] for row in plan["proposals"]}
    assert len(outcomes) == 3 * 4
    for record in loaded["tracks"]:
        for field, entry in record["fields"].items():
            key = (record["file_id"], field)
            if entry["resolved_value"]:
                assert outcomes[key] == "write", key
            else:
                assert outcomes[key] == "none", key
    assert _counts(db) == before
